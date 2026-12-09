"""Pure-stdlib structured config indexer backend for Lantern (TOML, JSON/JSONC, YAML).

Zero external dependencies (Python 3.11+ stdlib only). Produces standard Lantern records
(SymbolRec, OccRec, RelRec, FactRec) for `.toml`, `.json`, `.jsonc`, `.yaml`, and `.yml`
files, including:
- Tables/sections/objects as `"namespace"` symbols and scalar/array entries as `"variable"`
  symbols with concise previews and automatic redaction of secret-looking keys.
- Single-line definition occurrences with exact 1-based line and column coordinates.
- Leading comment extraction (`#`, `//`, `/* ... */`) attached as `documentation`.
- YAML `&anchor` / `*alias` resolution emitting `RelRec("uses", ...)` + reference `OccRec`.
- Cross-file `RelRec("includes", ...)` edges when string values reference actual files inside
  the repository (including Cargo workspace members / `path` deps, `package.json` entrypoints,
  `tsconfig.json` `extends`, and script/config paths in YAML), safely guarding against path
  traversal and self-references.
- `FactRec("external_use", ...)` for external dependencies in `Cargo.toml`, `package.json`,
  and `pyproject.toml`.
- Size (> 512 KB), minified-line (> 2500 chars), depth (<= 3), and per-file symbol (<= 200)
  safety guards.
"""

from __future__ import annotations

import glob
import os
import re
import tomllib
from dataclasses import dataclass
from typing import Any

from lantern.model import FactRec, IndexData, OccRec, RelRec, SymbolRec

name = "config-stdlib"

MAX_FILE_BYTES = 512 * 1024
MAX_LINE_LEN = 2500
MAX_SYMBOLS_PER_FILE = 200
MAX_DEPTH = 3
MAX_PREVIEW_LEN = 80

_TOML_EXTS = frozenset({".toml"})
_JSON_EXTS = frozenset({".json", ".jsonc"})
_YAML_EXTS = frozenset({".yaml", ".yml"})

_SECRET_KEY_RE = re.compile(
    r"(?:secret|token|password|passwd|api[_-]?key|private[_-]?key|credential|auth)",
    re.IGNORECASE,
)
_NON_SECRET_AUTH_RE = re.compile(
    r"author(?:s|ed|ing|ity|ities|ship|[_-]|(?=[A-Z])|$)",
    re.IGNORECASE,
)

_URL_PREFIXES = ("http://", "https://", "git://", "ssh://", "mailto:", "file://", "ftp://", "ws://", "wss://")

_PATH_HINT_KEYS = frozenset({
    "path", "paths", "file", "files", "config", "config_file", "script", "scripts",
    "entrypoint", "main", "module", "types", "typings", "browser", "bin", "exports",
    "extends", "members", "dockerfile", "env_file", "build", "include", "includes",
    "src", "source", "target", "template", "schema", "manifest", "readme", "license-file",
})

_CARGO_DEP_SECTIONS = frozenset({"dependencies", "dev-dependencies", "build-dependencies"})
_PKG_JSON_DEP_SECTIONS = frozenset({"dependencies", "devDependencies", "peerDependencies", "optionalDependencies"})
_PKG_JSON_ENTRY_KEYS = frozenset({"main", "module", "types", "typings", "browser", "bin", "exports"})
_JS_TS_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_YAML_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*[+-]?$")
_YAML_ANCHOR_RE = re.compile(r"&([A-Za-z0-9_.-]+)")
_YAML_ALIAS_RE = re.compile(r"(?:^|[\s\[{,:(-])(\*([A-Za-z0-9_.-]+))")


def available(cfg) -> tuple[bool, str]:
    return True, ""


# ---------------------------------------------------------------------------
# Shared Helpers (Redaction, Previews, Path Resolution, File Context)
# ---------------------------------------------------------------------------


def _is_secret_key(key_name: str, dotted: str = "") -> bool:
    for candidate in (key_name, dotted):
        if not candidate:
            continue
        cleaned = _NON_SECRET_AUTH_RE.sub("", candidate)
        if _SECRET_KEY_RE.search(cleaned):
            return True
    return False


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _truncate(text: str, limit: int = MAX_PREVIEW_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)] + "..."


def _format_scalar_preview(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if val is None:
        return "null"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        s = _collapse_ws(val)
        return f'"{_truncate(s, MAX_PREVIEW_LEN - 2)}"'
    return _truncate(_collapse_ws(str(val)))


def _format_signature(key_name: str, preview: str, dotted: str = "") -> str:
    if _is_secret_key(key_name, dotted):
        return f'{key_name} = "<redacted>"'
    return f"{key_name} = {_truncate(preview)}"


def _clean_doc(lines: list[str]) -> str | None:
    if not lines:
        return None
    cleaned = [ln.rstrip() for ln in lines]
    while cleaned and not cleaned[0]:
        cleaned.pop(0)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    if not cleaned:
        return None
    return "\n".join(cleaned)


def _format_of(path: str, cfg) -> str | None:
    ext = os.path.splitext(path)[1].lower()
    if ext in _TOML_EXTS:
        return "toml"
    if ext in _JSON_EXTS:
        return "json"
    if ext in _YAML_EXTS:
        return "yaml"
    if cfg is not None and hasattr(cfg, "language_of"):
        lang = cfg.language_of(path)
        if lang == "toml":
            return "toml"
        if lang in ("json", "jsonc"):
            return "json"
        if lang == "yaml":
            return "yaml"
    return None


def _sanitize_key_segment(seg: str) -> str:
    s = seg.strip()
    if not s:
        return "_"
    return re.sub(r"\s+", "_", s)


class _FileCtx:
    """Tracks per-file state: symbol cap, deterministic key uniqueness, refs, and facts."""

    def __init__(self, repo_real: str, rel_path: str, fmt: str, data: IndexData):
        self.repo_real = repo_real
        self.path = rel_path
        self.fmt = fmt
        self.data = data
        self.basename = os.path.basename(rel_path)
        self.dir_abs = os.path.realpath(os.path.join(repo_real, os.path.dirname(rel_path)))
        self.used_keys: set[str] = set()
        self.sym_count = 0
        self.seen_facts: set[tuple[str, str]] = set()
        self.is_cargo = self.basename == "Cargo.toml"
        self.is_pkg_json = self.basename == "package.json"
        self.is_pyproject = self.basename == "pyproject.toml"
        self.is_tsconfig = (
            self.basename in ("tsconfig.json", "jsconfig.json")
            or self.basename.startswith(("tsconfig.", "jsconfig."))
        ) and self.basename.endswith((".json", ".jsonc"))

    def make_key(self, dotted: str, line: int, col: int = 1) -> str:
        base = f"{self.fmt}:{self.path}:{dotted}"
        if base not in self.used_keys and base not in self.data.symbols:
            self.used_keys.add(base)
            return base
        with_line = f"{base}@{line}"
        if with_line not in self.used_keys and with_line not in self.data.symbols:
            self.used_keys.add(with_line)
            return with_line
        with_col = f"{base}@{line}:{col}"
        i = 2
        cand = with_col
        while cand in self.used_keys or cand in self.data.symbols:
            cand = f"{with_col}#{i}"
            i += 1
        self.used_keys.add(cand)
        return cand

    def emit_symbol(
        self,
        *,
        dotted: str,
        sym_name: str,
        kind: str,
        start: tuple[int, int],
        end: tuple[int, int],
        name_line: int,
        name_start_col: int,
        name_end_col: int,
        parent_key: str | None,
        signature: str,
        documentation: str | None = None,
        depth: int = 1,
    ) -> str | None:
        if depth > MAX_DEPTH or self.sym_count >= MAX_SYMBOLS_PER_FILE:
            return None
        key = self.make_key(dotted, name_line, name_start_col)
        if name_end_col <= name_start_col:
            name_end_col = name_start_col + max(1, len(sym_name))
        rec = SymbolRec(
            key=key,
            name=sym_name,
            qualified_name=dotted,
            kind=kind,
            path=self.path,
            start=start,
            end=end,
            name_pos=(name_line, name_start_col),
            is_definition=True,
            parent_key=parent_key,
            display_name=signature,
            signature=signature,
            documentation=documentation,
        )
        self.data.add_symbol(rec)
        self.data.occurrences.add(
            OccRec(
                key=key,
                path=self.path,
                start_line=name_line,
                start_col=name_start_col,
                end_line=name_line,
                end_col=name_end_col,
                role="definition",
                enclosing_key=parent_key,
            )
        )
        self.sym_count += 1
        return key

    def update_symbol_end(self, key: str | None, end: tuple[int, int]) -> None:
        if not key:
            return
        rec = self.data.symbols.get(key)
        if rec is not None and end > rec.end:
            rec.end = end

    def emit_external_dep(self, dep: str, line: int) -> None:
        dep = dep.strip()
        if not dep:
            return
        sig = (self.path, dep)
        if sig in self.seen_facts:
            return
        self.seen_facts.add(sig)
        self.data.facts.append(
            FactRec("external_use", dep, path=self.path, line=line, source="config-stdlib")
        )

    def _resolve_file_candidate(self, cand: str) -> str | None:
        if not cand or "\x00" in cand or os.path.isabs(cand):
            return None
        if cand.startswith(_URL_PREFIXES):
            return None
        for base in (self.dir_abs, self.repo_real):
            try:
                full = os.path.realpath(os.path.join(base, cand))
                if os.path.commonpath([self.repo_real, full]) != self.repo_real:
                    continue
            except (ValueError, OSError):
                continue
            if os.path.isfile(full):
                rel = os.path.relpath(full, self.repo_real).replace(os.sep, "/")
                if rel != self.path:
                    return rel
        return None

    def _resolve_dir_manifest(self, cand: str, manifest_name: str) -> list[str]:
        if not cand or "\x00" in cand or os.path.isabs(cand) or cand.startswith(_URL_PREFIXES):
            return []
        hits: list[str] = []
        # Support glob patterns like crates/* in Cargo workspace members
        if any(ch in cand for ch in ("*", "?")):
            for base in (self.dir_abs, self.repo_real):
                pattern = os.path.join(base, cand)
                for match in sorted(glob.glob(pattern)):
                    try:
                        full = os.path.realpath(os.path.join(match, manifest_name) if os.path.isdir(match) else match)
                        if os.path.commonpath([self.repo_real, full]) != self.repo_real:
                            continue
                    except (ValueError, OSError):
                        continue
                    if os.path.isfile(full):
                        rel = os.path.relpath(full, self.repo_real).replace(os.sep, "/")
                        if rel != self.path and rel not in hits:
                            hits.append(rel)
                if hits:
                    break
            return hits

        target = self._resolve_file_candidate(os.path.join(cand, manifest_name))
        if target:
            hits.append(target)
        return hits

    def _emit_include(self, target_rel: str, line: int) -> None:
        if target_rel and target_rel != self.path:
            self.data.relationships.add(
                RelRec(
                    "includes",
                    src_path=self.path,
                    dst_path=target_rel,
                    site_path=self.path,
                    site_line=line,
                )
            )

    def scan_string_refs(
        self,
        raw_value: str,
        line: int,
        key_name: str = "",
        dotted: str = "",
    ) -> None:
        if not raw_value or len(raw_value) > 1000:
            return
        if _is_secret_key(key_name, dotted):
            return

        key_lower = key_name.lower()
        dotted_lower = dotted.lower()
        is_path_hint = (
            key_lower in _PATH_HINT_KEYS
            or any(part in _PATH_HINT_KEYS for part in dotted_lower.split("."))
        )

        # Multi-line strings (e.g. YAML block scalars with shell commands): scan line by line
        if "\n" in raw_value:
            for offset, subline in enumerate(raw_value.split("\n")):
                self.scan_string_refs(subline, line + offset, key_name=key_name, dotted=dotted)
            return

        val = raw_value.strip()
        if not val or val.startswith(_URL_PREFIXES):
            return

        # 1. Cargo.toml specific resolution: workspace members & local path dependencies
        if self.is_cargo and (
            key_lower in ("path", "members", "exclude")
            or dotted_lower.endswith((".path", ".members"))
            or dotted_lower == "workspace.members"
        ):
            for hit in self._resolve_dir_manifest(val, "Cargo.toml"):
                self._emit_include(hit, line)
            direct = self._resolve_file_candidate(val)
            if direct:
                self._emit_include(direct, line)
            return

        # 2. tsconfig.json / jsconfig.json extends & references
        if self.is_tsconfig and (key_lower in ("extends", "path") or dotted_lower.endswith((".extends", ".path"))):
            for cand in (val, f"{val}.json", os.path.join(val, "tsconfig.json")):
                hit = self._resolve_file_candidate(cand)
                if hit:
                    self._emit_include(hit, line)
                    return

        # 3. package.json file:/link: local dependencies & JS/TS entry points
        if self.is_pkg_json:
            if val.startswith(("file:", "link:")):
                local = val.split(":", 1)[1].strip()
                direct = self._resolve_file_candidate(local)
                if direct:
                    self._emit_include(direct, line)
                    return
                for hit in self._resolve_dir_manifest(local, "package.json"):
                    self._emit_include(hit, line)
                return
            if key_lower in _PKG_JSON_ENTRY_KEYS or any(
                part in _PKG_JSON_ENTRY_KEYS for part in dotted_lower.split(".")
            ):
                direct = self._resolve_file_candidate(val)
                if direct:
                    self._emit_include(direct, line)
                    return
                if not os.path.splitext(val)[1]:
                    for ext in _JS_TS_EXTS:
                        hit = self._resolve_file_candidate(val + ext)
                        if hit:
                            self._emit_include(hit, line)
                            return
                    for ext in (".ts", ".js"):
                        hit = self._resolve_file_candidate(os.path.join(val, "index" + ext))
                        if hit:
                            self._emit_include(hit, line)
                            return

        # 4. Whole-string direct file check (require '/' or '.' unless key is a path hint)
        if "/" in val or "." in val or is_path_hint:
            hit = self._resolve_file_candidate(val)
            if hit:
                self._emit_include(hit, line)
                return

        # 5. Docker volume syntax (./host/file.yaml:/container/path[:ro])
        if ":" in val and not val.startswith(_URL_PREFIXES) and " " not in val:
            host_part = val.split(":", 1)[0].strip()
            if host_part and ("/" in host_part or "." in host_part):
                hit = self._resolve_file_candidate(host_part)
                if hit:
                    self._emit_include(hit, line)
                    return

        # 6. Tokenize command / compound strings (e.g. "python3 scripts/run.py --cfg=config/prod.yaml")
        if any(ch in val for ch in (" ", "\t", "=", ";", "&", "|")):
            for tok in re.split(r"[\s;&|]+", val):
                tok = tok.strip("\"'()[]{},;")
                if not tok or tok.startswith(_URL_PREFIXES):
                    continue
                candidates = [tok]
                if "=" in tok:
                    rhs = tok.split("=", 1)[1].strip("\"'()[]{},;")
                    if rhs:
                        candidates.append(rhs)
                if ":" in tok and not tok.startswith(_URL_PREFIXES):
                    lhs = tok.split(":", 1)[0].strip("\"'")
                    if lhs:
                        candidates.append(lhs)
                for cand in candidates:
                    if ("/" in cand or "." in cand) and not cand.startswith("-"):
                        hit = self._resolve_file_candidate(cand)
                        if hit:
                            self._emit_include(hit, line)
                            break


# ---------------------------------------------------------------------------
# TOML Parser (Character-level, 1-based line/col accurate, stdlib only)
# ---------------------------------------------------------------------------


@dataclass
class _TomlVal:
    kind: str  # "str", "array", "inline_table", "scalar"
    value: Any
    start: tuple[int, int]
    end: tuple[int, int]


class _TomlScanner:
    def __init__(self, text: str):
        self.text = text
        self.n = len(text)
        self.i = 0
        self.line = 1
        self.col = 1
        if self.n > 0 and self.text[0] == "\ufeff":
            self.i = 1
            self.col = 2

    def _peek(self, offset: int = 0) -> str:
        idx = self.i + offset
        return self.text[idx] if idx < self.n else ""

    def _advance(self, count: int = 1) -> str:
        out = self.text[self.i : self.i + count]
        for ch in out:
            if ch == "\n":
                self.line += 1
                self.col = 1
            else:
                self.col += 1
        self.i += len(out)
        return out

    def _skip_ws_inline(self) -> None:
        while self.i < self.n and self.text[self.i] in (" ", "\t", "\r"):
            self._advance()

    def _skip_to_eol(self) -> None:
        while self.i < self.n and self.text[self.i] != "\n":
            self._advance()
        if self.i < self.n and self.text[self.i] == "\n":
            self._advance()

    def _skip_ws_and_comments_multiline(self) -> None:
        while self.i < self.n:
            ch = self.text[self.i]
            if ch in (" ", "\t", "\r", "\n"):
                self._advance()
            elif ch == "#":
                self._skip_to_eol()
            else:
                break

    def _read_basic_string(self, multiline: bool) -> tuple[str, tuple[int, int], tuple[int, int]]:
        start = (self.line, self.col)
        delim = '"""' if multiline else '"'
        self._advance(len(delim))
        if multiline and self._peek() == "\n":
            self._advance()
        chars: list[str] = []
        while self.i < self.n:
            if multiline and self.text.startswith('"""', self.i):
                # TOML allows up to 2 extra quotes right before closing """
                q_count = 0
                while self._peek(q_count) == '"':
                    q_count += 1
                if q_count > 3:
                    extra = min(2, q_count - 3)
                    chars.append('"' * extra)
                    self._advance(extra)
                self._advance(3)
                return "".join(chars), start, (self.line, self.col)
            if not multiline and self.text[self.i] == '"':
                self._advance()
                return "".join(chars), start, (self.line, self.col)
            ch = self.text[self.i]
            if ch == "\\" and self.i + 1 < self.n:
                self._advance()
                nxt = self._peek()
                if multiline and nxt in (" ", "\t", "\r", "\n"):
                    while self.i < self.n and self.text[self.i] in (" ", "\t", "\r", "\n"):
                        self._advance()
                    continue
                esc_map = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
                if nxt in esc_map:
                    chars.append(esc_map[nxt])
                    self._advance()
                elif nxt == "u" and self.i + 5 <= self.n:
                    hx = self.text[self.i + 1 : self.i + 5]
                    self._advance(5)
                    try:
                        cp = int(hx, 16)
                        chars.append("\ufffd" if 0xD800 <= cp <= 0xDFFF else chr(cp))
                    except ValueError:
                        chars.append("\\u" + hx)
                elif nxt == "U" and self.i + 9 <= self.n:
                    hx = self.text[self.i + 1 : self.i + 9]
                    self._advance(9)
                    try:
                        cp = int(hx, 16)
                        chars.append("\ufffd" if (0xD800 <= cp <= 0xDFFF or cp > 0x10FFFF) else chr(cp))
                    except ValueError:
                        chars.append("\\U" + hx)
                else:
                    chars.append(nxt)
                    self._advance()
                continue
            if not multiline and ch == "\n":
                break
            chars.append(ch)
            self._advance()
        return "".join(chars), start, (self.line, self.col)

    def _read_literal_string(self, multiline: bool) -> tuple[str, tuple[int, int], tuple[int, int]]:
        start = (self.line, self.col)
        delim = "'''" if multiline else "'"
        self._advance(len(delim))
        if multiline and self._peek() == "\n":
            self._advance()
        chars: list[str] = []
        while self.i < self.n:
            if multiline and self.text.startswith("'''", self.i):
                q_count = 0
                while self._peek(q_count) == "'":
                    q_count += 1
                if q_count > 3:
                    extra = min(2, q_count - 3)
                    chars.append("'" * extra)
                    self._advance(extra)
                self._advance(3)
                return "".join(chars), start, (self.line, self.col)
            if not multiline and self.text[self.i] == "'":
                self._advance()
                return "".join(chars), start, (self.line, self.col)
            ch = self.text[self.i]
            if not multiline and ch == "\n":
                break
            chars.append(ch)
            self._advance()
        return "".join(chars), start, (self.line, self.col)

    def _read_key_segment(self) -> tuple[str, tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]] | None:
        self._skip_ws_inline()
        if self.i >= self.n:
            return None
        ch = self.text[self.i]
        if ch == '"':
            val, st, en = self._read_basic_string(False)
            # Name span inside quotes if non-empty
            inner_st = (st[0], st[1] + 1) if en[1] - st[1] > 2 else st
            inner_en = (en[0], en[1] - 1) if en[1] - st[1] > 2 else en
            return val, inner_st, inner_en, st, en
        if ch == "'":
            val, st, en = self._read_literal_string(False)
            inner_st = (st[0], st[1] + 1) if en[1] - st[1] > 2 else st
            inner_en = (en[0], en[1] - 1) if en[1] - st[1] > 2 else en
            return val, inner_st, inner_en, st, en
        start = (self.line, self.col)
        buf: list[str] = []
        while self.i < self.n and (self.text[self.i].isalnum() or self.text[self.i] in ("_", "-")):
            buf.append(self.text[self.i])
            self._advance()
        if not buf:
            return None
        end = (self.line, self.col)
        return "".join(buf), start, end, start, end

    def _read_dotted_key(self) -> list[tuple[str, tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]]]:
        segs: list[tuple[str, tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]]] = []
        first = self._read_key_segment()
        if first is None:
            return segs
        segs.append(first)
        while True:
            self._skip_ws_inline()
            if self._peek() == ".":
                self._advance()
                nxt = self._read_key_segment()
                if nxt is None:
                    break
                segs.append(nxt)
            else:
                break
        return segs

    def _read_value(self, depth: int = 0) -> _TomlVal:
        self._skip_ws_inline()
        start = (self.line, self.col)
        if self.i >= self.n or depth > 32:
            return _TomlVal("scalar", "", start, start)
        if self.text.startswith('"""', self.i):
            s, st, en = self._read_basic_string(True)
            return _TomlVal("str", s, st, en)
        if self.text.startswith("'''", self.i):
            s, st, en = self._read_literal_string(True)
            return _TomlVal("str", s, st, en)
        ch = self.text[self.i]
        if ch == '"':
            s, st, en = self._read_basic_string(False)
            return _TomlVal("str", s, st, en)
        if ch == "'":
            s, st, en = self._read_literal_string(False)
            return _TomlVal("str", s, st, en)
        if ch == "[":
            self._advance()
            items: list[_TomlVal] = []
            while self.i < self.n:
                self._skip_ws_and_comments_multiline()
                if self.i >= self.n or self._peek() == "]":
                    if self._peek() == "]":
                        self._advance()
                    break
                items.append(self._read_value(depth + 1))
                self._skip_ws_and_comments_multiline()
                if self._peek() == ",":
                    self._advance()
                elif self._peek() == "]":
                    self._advance()
                    break
                else:
                    # Recover gracefully
                    if self._peek() not in ("", "]"):
                        self._advance()
            return _TomlVal("array", items, start, (self.line, self.col))
        if ch == "{":
            self._advance()
            entries: list[tuple[list[str], _TomlVal, tuple[int, int]]] = []
            while self.i < self.n:
                self._skip_ws_and_comments_multiline()
                if self.i >= self.n or self._peek() == "}":
                    if self._peek() == "}":
                        self._advance()
                    break
                k_segs = self._read_dotted_key()
                if not k_segs:
                    self._advance()
                    continue
                self._skip_ws_inline()
                if self._peek() == "=":
                    self._advance()
                    val = self._read_value(depth + 1)
                    entries.append(([s[0] for s in k_segs], val, k_segs[0][1]))
                self._skip_ws_and_comments_multiline()
                if self._peek() == ",":
                    self._advance()
                elif self._peek() == "}":
                    self._advance()
                    break
            return _TomlVal("inline_table", entries, start, (self.line, self.col))

        # Bare scalar (int, float, bool, date/time)
        buf: list[str] = []
        last_non_ws = start
        while self.i < self.n:
            c2 = self.text[self.i]
            if c2 in ("\n", "#", ",", "]", "}"):
                break
            buf.append(c2)
            self._advance()
            if c2 not in (" ", "\t", "\r"):
                last_non_ws = (self.line, self.col)
        raw = "".join(buf).strip()
        return _TomlVal("scalar", raw, start, last_non_ws)


def _toml_val_preview(val: _TomlVal, parent_dotted: str = "") -> str:
    if val.kind == "str":
        return _format_scalar_preview(val.value)
    if val.kind == "scalar":
        return _truncate(_collapse_ws(str(val.value)))
    if val.kind == "array":
        parts = [_toml_val_preview(it, parent_dotted) for it in val.value[:6]]
        suffix = ", ..." if len(val.value) > 6 else ""
        return _truncate("[" + ", ".join(parts) + suffix + "]")
    if val.kind == "inline_table":
        parts: list[str] = []
        for kparts, vnode, _ in val.value[:5]:
            kstr = ".".join(kparts)
            child_dotted = f"{parent_dotted}.{kstr}" if parent_dotted else kstr
            if _is_secret_key(kparts[-1], child_dotted):
                parts.append(f'{kstr} = "<redacted>"')
            else:
                parts.append(f"{kstr} = {_toml_val_preview(vnode, child_dotted)}")
        suffix = ", ..." if len(val.value) > 5 else ""
        return _truncate("{ " + ", ".join(parts) + suffix + " }")
    return ""


def _scan_toml_val_refs(ctx: _FileCtx, val: _TomlVal, key_name: str, dotted: str) -> None:
    if _is_secret_key(key_name, dotted):
        return
    if val.kind == "str":
        ctx.scan_string_refs(val.value, val.start[0], key_name=key_name, dotted=dotted)
    elif val.kind == "array":
        for item in val.value:
            _scan_toml_val_refs(ctx, item, key_name, dotted)
    elif val.kind == "inline_table":
        for kparts, vnode, _ in val.value:
            sub_key = kparts[-1]
            sub_dotted = f"{dotted}.{'.'.join(kparts)}" if dotted else ".".join(kparts)
            _scan_toml_val_refs(ctx, vnode, sub_key, sub_dotted)


def _is_cargo_dep_table(parts: list[str]) -> bool:
    if not parts:
        return False
    if len(parts) == 1 and parts[0] in _CARGO_DEP_SECTIONS:
        return True
    if parts == ["workspace", "dependencies"]:
        return True
    if len(parts) == 3 and parts[0] == "target" and parts[2] in _CARGO_DEP_SECTIONS:
        return True
    return False


def _cargo_dep_subtable_name(parts: list[str]) -> str | None:
    if len(parts) == 2 and parts[0] in _CARGO_DEP_SECTIONS:
        return parts[1]
    if len(parts) == 3 and parts[0] == "workspace" and parts[1] == "dependencies":
        return parts[2]
    if len(parts) == 4 and parts[0] == "target" and parts[2] in _CARGO_DEP_SECTIONS:
        return parts[3]
    return None


def _parse_pep508_name(req: str) -> str | None:
    if "@ file:" in req or "@file:" in req:
        return None
    m = _PEP508_NAME_RE.match(req)
    return m.group(1) if m else None


def _parse_toml(ctx: _FileCtx, text: str) -> None:
    # Validate with stdlib tomllib (non-fatal warning if invalid)
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        ctx.data.warnings.append(f"{ctx.path}: invalid TOML ({exc})")

    sc = _TomlScanner(text)
    pending_docs: list[str] = []
    current_table_parts: list[str] = []
    current_table_key: str | None = None
    table_keys: dict[tuple[str, ...], str] = {}
    last_content_end: tuple[int, int] = (1, 1)

    # Track Cargo [dependencies.<crate>] subtables so we omit external_use if `path =` appears inside
    cargo_subtable_deps: dict[tuple[str, ...], tuple[str, int, bool]] = {}
    # Track dotted keys inside [dependencies] like `foo.path = "../foo"`
    cargo_dotted_local: set[tuple[tuple[str, ...], str]] = set()
    cargo_deferred_deps: list[tuple[tuple[str, ...], str, int]] = []

    while sc.i < sc.n:
        # Process leading blank lines and comments
        sc._skip_ws_inline()
        if sc.i >= sc.n:
            break
        ch = sc._peek()
        if ch == "\n":
            sc._advance()
            pending_docs.clear()
            continue
        if ch == "#":
            sc._advance()
            comment_start = sc.i
            while sc.i < sc.n and sc.text[sc.i] != "\n":
                sc._advance()
            comment_text = sc.text[comment_start : sc.i]
            if comment_text.startswith(" "):
                comment_text = comment_text[1:]
            pending_docs.append(comment_text)
            if sc._peek() == "\n":
                sc._advance()
            continue

        # Table header: [table] or [[array.of.tables]]
        if ch == "[":
            # Close previous table extent
            if current_table_key:
                ctx.update_symbol_end(current_table_key, last_content_end)

            hdr_start = (sc.line, sc.col)
            is_aot = sc.text.startswith("[[", sc.i)
            sc._advance(2 if is_aot else 1)
            segs = sc._read_dotted_key()
            sc._skip_ws_inline()
            if is_aot and sc.text.startswith("]]", sc.i):
                sc._advance(2)
            elif sc._peek() == "]":
                sc._advance()
            hdr_end = (sc.line, sc.col)
            last_content_end = hdr_end
            sc._skip_to_eol()

            doc = _clean_doc(pending_docs)
            pending_docs.clear()

            if not segs:
                continue

            parts = [s[0] for s in segs]
            dotted = ".".join(parts)
            depth = len(parts)
            parent_key = table_keys.get(tuple(parts[:-1])) if len(parts) > 1 else None
            name_line = segs[0][3][0]
            name_start_col = segs[0][3][1]
            name_end_col = segs[-1][4][1] if segs[-1][4][0] == name_line else name_start_col + len(dotted)
            sig = f"[[{dotted}]]" if is_aot else f"[{dotted}]"

            skey = ctx.emit_symbol(
                dotted=dotted,
                sym_name=parts[-1],
                kind="namespace",
                start=hdr_start,
                end=hdr_end,
                name_line=name_line,
                name_start_col=name_start_col,
                name_end_col=name_end_col,
                parent_key=parent_key,
                signature=sig,
                documentation=doc,
                depth=depth,
            )
            current_table_parts = parts
            current_table_key = skey
            if skey:
                table_keys[tuple(parts)] = skey

            if ctx.is_cargo:
                sub_dep = _cargo_dep_subtable_name(parts)
                if sub_dep:
                    cargo_subtable_deps[tuple(parts)] = (sub_dep, name_line, False)
            continue

        # Key = value
        k_segs = sc._read_dotted_key()
        if not k_segs:
            pending_docs.clear()
            sc._skip_to_eol()
            continue
        sc._skip_ws_inline()
        if sc._peek() != "=":
            pending_docs.clear()
            sc._skip_to_eol()
            continue
        sc._advance()  # consume '='
        val = sc._read_value()
        last_content_end = val.end
        sc._skip_to_eol()

        doc = _clean_doc(pending_docs)
        pending_docs.clear()

        key_parts = [s[0] for s in k_segs]
        full_parts = current_table_parts + key_parts
        dotted = ".".join(full_parts)
        depth = len(full_parts)
        leaf_name = key_parts[-1]
        if len(k_segs) == 1:
            key_start = k_segs[0][1]
            name_line = key_start[0]
            name_start_col = key_start[1]
            name_end_col = k_segs[0][2][1] if k_segs[0][2][0] == name_line else name_start_col + len(leaf_name)
        else:
            key_start = k_segs[0][3]
            name_line = key_start[0]
            name_start_col = key_start[1]
            name_end_col = (
                k_segs[-1][4][1] if k_segs[-1][4][0] == name_line else name_start_col + len(".".join(key_parts))
            )

        parent_key = current_table_key
        if len(key_parts) > 1:
            parent_key = table_keys.get(tuple(full_parts[:-1]), current_table_key)

        preview = _toml_val_preview(val, dotted)
        sig = _format_signature(leaf_name, preview, dotted)

        ctx.emit_symbol(
            dotted=dotted,
            sym_name=leaf_name,
            kind="variable",
            start=key_start,
            end=val.end,
            name_line=name_line,
            name_start_col=name_start_col,
            name_end_col=name_end_col,
            parent_key=parent_key,
            signature=sig,
            documentation=doc,
            depth=depth,
        )
        if current_table_key:
            ctx.update_symbol_end(current_table_key, val.end)

        # Cross-file references
        _scan_toml_val_refs(ctx, val, leaf_name, dotted)

        # Cargo.toml dependency facts
        if ctx.is_cargo:
            cur_tup = tuple(current_table_parts)
            if cur_tup in cargo_subtable_deps and key_parts == ["path"]:
                dep_n, dep_l, _ = cargo_subtable_deps[cur_tup]
                cargo_subtable_deps[cur_tup] = (dep_n, dep_l, True)
            elif _is_cargo_dep_table(current_table_parts):
                if len(key_parts) == 1:
                    has_local_path = False
                    if val.kind == "inline_table":
                        has_local_path = any(kp == ["path"] for kp, _, _ in val.value)
                    if not has_local_path:
                        cargo_deferred_deps.append((cur_tup, key_parts[0], name_line))
                elif len(key_parts) == 2:
                    if key_parts[1] == "path":
                        cargo_dotted_local.add((cur_tup, key_parts[0]))
                    else:
                        cargo_deferred_deps.append((cur_tup, key_parts[0], name_line))

        # pyproject.toml dependency facts
        if ctx.is_pyproject:
            if (current_table_parts == ["project"] and key_parts == ["dependencies"]) or (
                current_table_parts in (["project", "optional-dependencies"], ["dependency-groups"])
            ):
                if val.kind == "array":
                    for elem in val.value:
                        if elem.kind == "str":
                            pkg = _parse_pep508_name(elem.value)
                            if pkg:
                                ctx.emit_external_dep(pkg, elem.start[0])
            elif current_table_parts == ["project", "dependencies"] or (
                len(current_table_parts) >= 3
                and current_table_parts[0] == "tool"
                and current_table_parts[1] == "poetry"
                and current_table_parts[2] in ("dependencies", "dev-dependencies")
            ):
                dep_name = key_parts[0]
                if dep_name.lower() != "python":
                    has_local_path = val.kind == "inline_table" and any(kp == ["path"] for kp, _, _ in val.value)
                    if not has_local_path:
                        ctx.emit_external_dep(dep_name, name_line)

    if current_table_key:
        ctx.update_symbol_end(current_table_key, last_content_end)

    # Flush Cargo external_use facts
    if ctx.is_cargo:
        for cur_tup, dep_name, dep_line in cargo_deferred_deps:
            if (cur_tup, dep_name) not in cargo_dotted_local:
                ctx.emit_external_dep(dep_name, dep_line)
        for dep_name, dep_line, is_local in cargo_subtable_deps.values():
            if not is_local:
                ctx.emit_external_dep(dep_name, dep_line)


# ---------------------------------------------------------------------------
# JSON / JSONC Recursive-Descent Parser (1-based line/col accurate)
# ---------------------------------------------------------------------------


@dataclass
class _JNode:
    kind: str  # "object", "array", "string", "number", "bool", "null"
    value: Any
    start: tuple[int, int]
    end: tuple[int, int]


@dataclass
class _JMember:
    key: str
    key_start: tuple[int, int]
    key_name_start: tuple[int, int]
    key_name_end: tuple[int, int]
    value: _JNode
    doc: str | None = None


class _JsonParseError(Exception):
    def __init__(self, msg: str, line: int, col: int):
        super().__init__(f"{msg} at line {line}, col {col}")
        self.line = line
        self.col = col


class _JsonParser:
    def __init__(self, text: str, allow_comments: bool):
        self.text = text
        self.n = len(text)
        self.i = 0
        self.line = 1
        self.col = 1
        self.allow_comments = allow_comments
        if self.n > 0 and self.text[0] == "\ufeff":
            self.i = 1
            self.col = 2

    def _peek(self, offset: int = 0) -> str:
        idx = self.i + offset
        return self.text[idx] if idx < self.n else ""

    def _advance(self, count: int = 1) -> str:
        out = self.text[self.i : self.i + count]
        for ch in out:
            if ch == "\n":
                self.line += 1
                self.col = 1
            else:
                self.col += 1
        self.i += len(out)
        return out

    def _skip_ws_and_comments(self, collect_docs: bool = False) -> list[str]:
        docs: list[str] = []
        newline_run = 0
        while self.i < self.n:
            ch = self.text[self.i]
            if ch in (" ", "\t", "\r"):
                self._advance()
            elif ch == "\n":
                self._advance()
                newline_run += 1
                if collect_docs and newline_run >= 2:
                    docs.clear()
            elif ch == "/" and self._peek(1) == "/":
                if not self.allow_comments:
                    raise _JsonParseError("unexpected '//' comment in strict JSON", self.line, self.col)
                newline_run = 0
                self._advance(2)
                start_i = self.i
                while self.i < self.n and self.text[self.i] != "\n":
                    self._advance()
                if collect_docs:
                    cmt = self.text[start_i : self.i]
                    if cmt.startswith(" "):
                        cmt = cmt[1:]
                    docs.append(cmt)
            elif ch == "/" and self._peek(1) == "*":
                if not self.allow_comments:
                    raise _JsonParseError("unexpected '/*' comment in strict JSON", self.line, self.col)
                newline_run = 0
                self._advance(2)
                start_i = self.i
                end_pos = self.text.find("*/", self.i)
                if end_pos == -1:
                    raw = self.text[start_i:]
                    self._advance(self.n - self.i)
                else:
                    raw = self.text[start_i:end_pos]
                    self._advance((end_pos - self.i) + 2)
                if collect_docs:
                    for ln in raw.split("\n"):
                        s = ln.strip()
                        if s.startswith("*"):
                            s = s[1:]
                            if s.startswith(" "):
                                s = s[1:]
                        docs.append(s)
            else:
                break
        return docs

    def parse(self) -> _JNode:
        self._skip_ws_and_comments(collect_docs=False)
        node = self._parse_value(0)
        self._skip_ws_and_comments(collect_docs=False)
        if self.i < self.n:
            raise _JsonParseError(f"unexpected trailing character {self._peek()!r}", self.line, self.col)
        return node

    def _parse_value(self, depth: int) -> _JNode:
        if depth > 128:
            raise _JsonParseError("maximum JSON nesting depth exceeded", self.line, self.col)
        self._skip_ws_and_comments(collect_docs=False)
        if self.i >= self.n:
            raise _JsonParseError("unexpected end of input", self.line, self.col)
        ch = self.text[self.i]
        if ch == "{":
            return self._parse_object(depth)
        if ch == "[":
            return self._parse_array(depth)
        if ch == '"':
            val, st, en, _, _ = self._parse_string()
            return _JNode("string", val, st, en)
        if ch == "-" or ch.isdigit():
            return self._parse_number()
        if self.text.startswith("true", self.i):
            st = (self.line, self.col)
            self._advance(4)
            return _JNode("bool", True, st, (self.line, self.col))
        if self.text.startswith("false", self.i):
            st = (self.line, self.col)
            self._advance(5)
            return _JNode("bool", False, st, (self.line, self.col))
        if self.text.startswith("null", self.i):
            st = (self.line, self.col)
            self._advance(4)
            return _JNode("null", None, st, (self.line, self.col))
        raise _JsonParseError(f"unexpected token {ch!r}", self.line, self.col)

    def _parse_string(self) -> tuple[str, tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]]:
        start = (self.line, self.col)
        self._advance()  # opening "
        inner_start = (self.line, self.col)
        chars: list[str] = []
        while self.i < self.n:
            ch = self.text[self.i]
            if ch == '"':
                inner_end = (self.line, self.col)
                self._advance()
                end = (self.line, self.col)
                if inner_end == inner_start:
                    inner_start, inner_end = start, end
                return "".join(chars), start, end, inner_start, inner_end
            if ch == "\\":
                self._advance()
                if self.i >= self.n:
                    raise _JsonParseError("unterminated escape in string", self.line, self.col)
                esc = self.text[self.i]
                esc_map = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
                if esc in esc_map:
                    chars.append(esc_map[esc])
                    self._advance()
                elif esc == "u" and self.i + 5 <= self.n:
                    hx = self.text[self.i + 1 : self.i + 5]
                    self._advance(5)
                    try:
                        code = int(hx, 16)
                        # Handle UTF-16 surrogate pairs
                        if 0xD800 <= code <= 0xDBFF and self.text.startswith("\\u", self.i) and self.i + 6 <= self.n:
                            hx2 = self.text[self.i + 2 : self.i + 6]
                            try:
                                low = int(hx2, 16)
                                if 0xDC00 <= low <= 0xDFFF:
                                    self._advance(6)
                                    cp = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                                    chars.append(chr(cp))
                                    continue
                            except ValueError:
                                pass
                        if 0xD800 <= code <= 0xDFFF:
                            chars.append("\ufffd")
                        else:
                            chars.append(chr(code))
                    except ValueError:
                        chars.append("\\u" + hx)
                else:
                    chars.append(esc)
                    self._advance()
                continue
            if ch == "\n":
                raise _JsonParseError("unterminated string literal", self.line, self.col)
            chars.append(ch)
            self._advance()
        raise _JsonParseError("unterminated string literal", start[0], start[1])

    def _parse_number(self) -> _JNode:
        start = (self.line, self.col)
        start_i = self.i
        if self._peek() == "-":
            self._advance()
        while self.i < self.n and self.text[self.i].isdigit():
            self._advance()
        if self._peek() == ".":
            self._advance()
            while self.i < self.n and self.text[self.i].isdigit():
                self._advance()
        if self._peek() in ("e", "E"):
            self._advance()
            if self._peek() in ("+", "-"):
                self._advance()
            while self.i < self.n and self.text[self.i].isdigit():
                self._advance()
        raw = self.text[start_i : self.i]
        return _JNode("number", raw, start, (self.line, self.col))

    def _parse_object(self, depth: int) -> _JNode:
        start = (self.line, self.col)
        self._advance()  # '{'
        members: list[_JMember] = []
        seen_comma = False
        while True:
            docs = self._skip_ws_and_comments(collect_docs=True)
            if self.i >= self.n:
                raise _JsonParseError("unterminated object", start[0], start[1])
            if self._peek() == "}":
                if seen_comma and not self.allow_comments:
                    raise _JsonParseError("trailing comma in object", self.line, self.col)
                self._advance()
                return _JNode("object", members, start, (self.line, self.col))
            seen_comma = False
            if self._peek() != '"':
                raise _JsonParseError(f"expected object key string, got {self._peek()!r}", self.line, self.col)
            key, k_st, _, name_st, name_en = self._parse_string()
            self._skip_ws_and_comments(collect_docs=False)
            if self._peek() != ":":
                raise _JsonParseError(f"expected ':' after key {key!r}", self.line, self.col)
            self._advance()
            val = self._parse_value(depth + 1)
            members.append(
                _JMember(
                    key=key,
                    key_start=k_st,
                    key_name_start=name_st,
                    key_name_end=name_en,
                    value=val,
                    doc=_clean_doc(docs),
                )
            )
            self._skip_ws_and_comments(collect_docs=False)
            ch = self._peek()
            if ch == ",":
                self._advance()
                seen_comma = True
                continue
            if ch == "}":
                self._advance()
                return _JNode("object", members, start, (self.line, self.col))
            raise _JsonParseError(f"expected ',' or '}}' in object, got {ch!r}", self.line, self.col)

    def _parse_array(self, depth: int) -> _JNode:
        start = (self.line, self.col)
        self._advance()  # '['
        items: list[_JNode] = []
        seen_comma = False
        while True:
            self._skip_ws_and_comments(collect_docs=False)
            if self.i >= self.n:
                raise _JsonParseError("unterminated array", start[0], start[1])
            if self._peek() == "]":
                if seen_comma and not self.allow_comments:
                    raise _JsonParseError("trailing comma in array", self.line, self.col)
                self._advance()
                return _JNode("array", items, start, (self.line, self.col))
            seen_comma = False
            items.append(self._parse_value(depth + 1))
            self._skip_ws_and_comments(collect_docs=False)
            ch = self._peek()
            if ch == ",":
                self._advance()
                seen_comma = True
                continue
            if ch == "]":
                self._advance()
                return _JNode("array", items, start, (self.line, self.col))
            raise _JsonParseError(f"expected ',' or ']' in array, got {ch!r}", self.line, self.col)


def _json_preview(node: _JNode) -> str:
    if node.kind == "string":
        return _format_scalar_preview(node.value)
    if node.kind == "number":
        return str(node.value)
    if node.kind == "bool":
        return "true" if node.value else "false"
    if node.kind == "null":
        return "null"
    if node.kind == "array":
        parts = [_json_preview(it) for it in node.value[:6]]
        suffix = ", ..." if len(node.value) > 6 else ""
        return _truncate("[" + ", ".join(parts) + suffix + "]")
    if node.kind == "object":
        return "{...}"
    return ""


def _scan_json_node_refs(ctx: _FileCtx, node: _JNode, key_name: str, dotted: str) -> None:
    if _is_secret_key(key_name, dotted):
        return
    if node.kind == "string":
        ctx.scan_string_refs(node.value, node.start[0], key_name=key_name, dotted=dotted)
    elif node.kind == "array":
        for item in node.value:
            _scan_json_node_refs(ctx, item, key_name, dotted)
    elif node.kind == "object":
        for m in node.value:
            sub_dotted = f"{dotted}.{m.key}" if dotted else m.key
            _scan_json_node_refs(ctx, m.value, m.key, sub_dotted)


def _walk_json_object(
    ctx: _FileCtx,
    obj: _JNode,
    prefix: str,
    parent_key: str | None,
    depth: int,
) -> None:
    for m in obj.value:
        dotted = f"{prefix}.{m.key}" if prefix else m.key
        name_line = m.key_name_start[0]
        name_start_col = m.key_name_start[1]
        name_end_col = (
            m.key_name_end[1] if m.key_name_end[0] == name_line else name_start_col + max(1, len(m.key))
        )

        # package.json external dependencies
        if ctx.is_pkg_json and depth == 1 and m.key in _PKG_JSON_DEP_SECTIONS and m.value.kind == "object":
            section_key = ctx.emit_symbol(
                dotted=dotted,
                sym_name=m.key,
                kind="namespace",
                start=m.key_start,
                end=m.value.end,
                name_line=name_line,
                name_start_col=name_start_col,
                name_end_col=name_end_col,
                parent_key=parent_key,
                signature=f"{m.key}: {{...}}",
                documentation=m.doc,
                depth=depth,
            )
            for dep_m in m.value.value:
                dep_dotted = f"{dotted}.{dep_m.key}"
                dn_line = dep_m.key_name_start[0]
                dn_sc = dep_m.key_name_start[1]
                dn_ec = (
                    dep_m.key_name_end[1]
                    if dep_m.key_name_end[0] == dn_line
                    else dn_sc + max(1, len(dep_m.key))
                )
                dep_sig = _format_signature(dep_m.key, _json_preview(dep_m.value), dep_dotted)
                ctx.emit_symbol(
                    dotted=dep_dotted,
                    sym_name=dep_m.key,
                    kind="variable",
                    start=dep_m.key_start,
                    end=dep_m.value.end,
                    name_line=dn_line,
                    name_start_col=dn_sc,
                    name_end_col=dn_ec,
                    parent_key=section_key,
                    signature=dep_sig,
                    documentation=dep_m.doc,
                    depth=depth + 1,
                )
                if dep_m.value.kind == "string" and dep_m.value.value.startswith(("file:", "link:")):
                    ctx.scan_string_refs(dep_m.value.value, dep_m.value.start[0], key_name=dep_m.key, dotted=dep_dotted)
                else:
                    ctx.emit_external_dep(dep_m.key, dn_line)
            continue

        if m.value.kind == "object":
            skey = ctx.emit_symbol(
                dotted=dotted,
                sym_name=m.key,
                kind="namespace",
                start=m.key_start,
                end=m.value.end,
                name_line=name_line,
                name_start_col=name_start_col,
                name_end_col=name_end_col,
                parent_key=parent_key,
                signature=f"{m.key}: {{...}}",
                documentation=m.doc,
                depth=depth,
            )
            _walk_json_object(ctx, m.value, dotted, skey, depth + 1)
        else:
            sig = _format_signature(m.key, _json_preview(m.value), dotted)
            ctx.emit_symbol(
                dotted=dotted,
                sym_name=m.key,
                kind="variable",
                start=m.key_start,
                end=m.value.end,
                name_line=name_line,
                name_start_col=name_start_col,
                name_end_col=name_end_col,
                parent_key=parent_key,
                signature=sig,
                documentation=m.doc,
                depth=depth,
            )
            _scan_json_node_refs(ctx, m.value, m.key, dotted)


def _parse_json(ctx: _FileCtx, text: str) -> None:
    ext = os.path.splitext(ctx.path)[1].lower()
    allow_comments = ext == ".jsonc" or ctx.is_tsconfig or "/.vscode/" in f"/{ctx.path}"
    parser = _JsonParser(text, allow_comments=allow_comments)
    try:
        root = parser.parse()
    except _JsonParseError as exc:
        # Retry with comments allowed if strict JSON failed on a comment-bearing file
        if not allow_comments and ("//" in text or "/*" in text):
            try:
                root = _JsonParser(text, allow_comments=True).parse()
                ctx.data.warnings.append(f"{ctx.path}: parsed as JSONC ({exc})")
            except _JsonParseError as exc2:
                ctx.data.warnings.append(f"{ctx.path}: invalid JSON ({exc2})")
                return
        else:
            ctx.data.warnings.append(f"{ctx.path}: invalid JSON ({exc})")
            return

    if root.kind == "object":
        _walk_json_object(ctx, root, "", None, 1)
    elif root.kind == "array":
        _scan_json_node_refs(ctx, root, "", "")


# ---------------------------------------------------------------------------
# YAML Indentation-Aware Pure-Stdlib Scanner
# ---------------------------------------------------------------------------


@dataclass
class _YamlScope:
    indent: int
    dotted: str
    sym_key: str | None
    depth: int
    is_list_item: bool = False


def _yaml_strip_inline_comment(text: str) -> str:
    """Return text up to an unquoted '#' preceded by whitespace (or at index 0)."""
    in_sq = False
    in_dq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "#" and (i == 0 or text[i - 1] in (" ", "\t")):
                return text[:i].rstrip()
        i += 1
    return text.rstrip()


def _yaml_split_key_value(content: str, base_col: int) -> tuple[str, int, int, str, int] | None:
    """Split a YAML mapping entry into (key_name, key_start_col, key_end_col, rest_value, val_start_col).

    All columns are 1-based; end_col is exclusive. Returns None if not a mapping entry.
    """
    n = len(content)
    if n == 0:
        return None
    if content[0] in ('"', "'"):
        quote = content[0]
        i = 1
        chars: list[str] = []
        while i < n:
            ch = content[i]
            if quote == '"' and ch == "\\" and i + 1 < n:
                nxt = content[i + 1]
                esc_map = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
                chars.append(esc_map.get(nxt, nxt))
                i += 2
                continue
            if quote == "'" and ch == "'" and i + 1 < n and content[i + 1] == "'":
                chars.append("'")
                i += 2
                continue
            if ch == quote:
                key_text = "".join(chars)
                name_start = base_col + 1 if i > 1 else base_col
                name_end = base_col + i if i > 1 else base_col + i + 1
                j = i + 1
                while j < n and content[j] in (" ", "\t"):
                    j += 1
                if j < n and content[j] == ":" and (j + 1 == n or content[j + 1] in (" ", "\t")):
                    k = j + 1
                    while k < n and content[k] in (" ", "\t"):
                        k += 1
                    return key_text, name_start, name_end, content[k:], base_col + k
                return None
            chars.append(ch)
            i += 1
        return None

    # Unquoted key: scan for ':' followed by EOL or whitespace, not inside flow brackets
    if content[0] in ("{", "[", "*", "&", "!", "?", "#"):
        return None
    i = 0
    while i < n:
        ch = content[i]
        if ch == ":" and (i + 1 == n or content[i + 1] in (" ", "\t")):
            raw_key = content[:i].rstrip()
            if not raw_key:
                return None
            # Reject keys containing '#' comment marker
            if " #" in raw_key:
                return None
            k = i + 1
            while k < n and content[k] in (" ", "\t"):
                k += 1
            return raw_key, base_col, base_col + len(raw_key), content[k:], base_col + k
        if ch == "#" and i > 0 and content[i - 1] in (" ", "\t"):
            return None
        i += 1
    return None


def _yaml_unquote(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        return (
            inner.replace('\\"', '"')
            .replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\\\", "\\")
        )
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _yaml_extract_aliases(text: str, base_col: int) -> list[tuple[str, int, int]]:
    """Find unquoted YAML *alias references in text, returning (alias_name, start_col, end_col)."""
    stripped = _yaml_strip_inline_comment(text)
    if "*" not in stripped:
        return []
    # Mask quoted regions with spaces so we never match '*' inside strings
    chars = list(stripped)
    in_sq = False
    in_dq = False
    i = 0
    n = len(chars)
    while i < n:
        ch = chars[i]
        if in_dq:
            chars[i] = " "
            if ch == "\\" and i + 1 < n:
                chars[i + 1] = " "
                i += 2
                continue
            if ch == '"':
                in_dq = False
        elif in_sq:
            chars[i] = " "
            if ch == "'" and i + 1 < n and chars[i + 1] == "'":
                chars[i + 1] = " "
                i += 2
                continue
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
                chars[i] = " "
            elif ch == "'":
                in_sq = True
                chars[i] = " "
        i += 1
    masked = "".join(chars)
    hits: list[tuple[str, int, int]] = []
    for m in _YAML_ALIAS_RE.finditer(masked):
        alias_tok = m.group(1)
        alias_name = m.group(2)
        sc = base_col + m.start(1)
        ec = sc + len(alias_tok)
        hits.append((alias_name, sc, ec))
    return hits


def _yaml_strip_anchor_and_tag(val_no_comment: str) -> tuple[str | None, str]:
    """Strip leading &anchor and/or !tag tokens from a YAML value, returning (anchor_name, remainder)."""
    s = val_no_comment.lstrip()
    anchor: str | None = None
    while s:
        if s.startswith("&"):
            m = _YAML_ANCHOR_RE.match(s)
            if not m:
                break
            anchor = m.group(1)
            s = s[m.end() :].lstrip()
        elif s.startswith("!"):
            parts = s.split(None, 1)
            s = parts[1].lstrip() if len(parts) > 1 else ""
        else:
            break
    return anchor, s


def _yaml_scan_flow_strings(ctx: _FileCtx, flow_text: str, line_no: int, key_name: str, dotted: str) -> None:
    """Scan elements of a YAML flow sequence/mapping like [a, "b/c.py"] for file refs."""
    inner = flow_text.strip()
    if len(inner) >= 2 and inner[0] in ("[", "{") and inner[-1] in ("]", "}"):
        inner = inner[1:-1]
    # Split on top-level commas respecting quotes
    parts: list[str] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_dq:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(inner):
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_dq = False
        elif in_sq:
            buf.append(ch)
            if ch == "'" and i + 1 < len(inner) and inner[i + 1] == "'":
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
                buf.append(ch)
            elif ch == "'":
                in_sq = True
                buf.append(ch)
            elif ch == ",":
                parts.append("".join(buf).strip())
                buf.clear()
                i += 1
                continue
            else:
                buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf).strip())
    for item in parts:
        if not item:
            continue
        if ":" in item and not item.startswith(_URL_PREFIXES):
            kv = _yaml_split_key_value(item, 1)
            if kv is not None:
                k, _, _, v, _ = kv
                ctx.scan_string_refs(_yaml_unquote(v), line_no, key_name=k, dotted=f"{dotted}.{k}" if dotted else k)
                continue
        ctx.scan_string_refs(_yaml_unquote(item), line_no, key_name=key_name, dotted=dotted)


def _yaml_peek_next_meaningful(lines: list[str], start_idx: int) -> tuple[int, int, str] | None:
    """Return (idx, indent, stripped_content) of next non-blank, non-comment, non-doc-marker line."""
    n = len(lines)
    for j in range(start_idx, n):
        raw = lines[j]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped in ("---", "...") or stripped.startswith(("--- ", "---\t", "... ", "...\t")):
            return None
        indent = len(raw) - len(raw.lstrip(" "))
        return j, indent, stripped
    return None


def _yaml_redact_flow(raw_flow: str, parent_dotted: str = "") -> str:
    """Recursively redact secret-keyed values inside YAML flow `{...}` / `[...]` collections."""
    n = len(raw_flow)

    def _skip_ws(pos: int) -> int:
        while pos < n and raw_flow[pos] in (" ", "\t", "\r", "\n"):
            pos += 1
        return pos

    def _read_quoted(pos: int) -> tuple[str, int]:
        q = raw_flow[pos]
        j = pos + 1
        while j < n:
            if q == '"' and raw_flow[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if q == "'" and raw_flow[j] == "'" and j + 1 < n and raw_flow[j + 1] == "'":
                j += 2
                continue
            if raw_flow[j] == q:
                return raw_flow[pos : j + 1], j + 1
            j += 1
        return raw_flow[pos:], n

    def _skip_value(pos: int) -> tuple[str, int]:
        pos = _skip_ws(pos)
        if pos >= n:
            return "", pos
        ch = raw_flow[pos]
        if ch in ('"', "'"):
            return _read_quoted(pos)
        if ch in ("{", "["):
            depth = 0
            j = pos
            while j < n:
                c = raw_flow[j]
                if c in ('"', "'"):
                    _, j = _read_quoted(j)
                    continue
                if c in ("{", "["):
                    depth += 1
                elif c in ("}", "]"):
                    depth -= 1
                    if depth == 0:
                        return raw_flow[pos : j + 1], j + 1
                j += 1
            return raw_flow[pos:], n
        j = pos
        while j < n and raw_flow[j] not in (",", "}", "]"):
            j += 1
        return raw_flow[pos:j].rstrip(), j

    def _redact_node(pos: int, dotted: str) -> tuple[str, int]:
        pos = _skip_ws(pos)
        if pos >= n:
            return "", pos
        ch = raw_flow[pos]
        if ch == "{":
            out_parts: list[str] = ["{"]
            j = _skip_ws(pos + 1)
            first = True
            while j < n and raw_flow[j] != "}":
                if raw_flow[j] == ",":
                    j = _skip_ws(j + 1)
                    continue
                if not first:
                    out_parts.append(", ")
                first = False
                # Parse key up to ':'
                if raw_flow[j] in ('"', "'"):
                    raw_k, k_end = _read_quoted(j)
                    k_clean = _yaml_unquote(raw_k)
                    j = _skip_ws(k_end)
                else:
                    k_st = j
                    while j < n and raw_flow[j] not in (":", ",", "}"):
                        j += 1
                    raw_k = raw_flow[k_st:j].strip()
                    k_clean = raw_k
                if j < n and raw_flow[j] == ":":
                    j = _skip_ws(j + 1)
                    sub_dotted = f"{dotted}.{k_clean}" if dotted else k_clean
                    if _is_secret_key(k_clean, sub_dotted):
                        _, j = _skip_value(j)
                        out_parts.append(f'{raw_k}: "<redacted>"')
                    else:
                        v_red, j = _redact_node(j, sub_dotted)
                        out_parts.append(f"{raw_k}: {v_red}")
                else:
                    out_parts.append(raw_k)
                j = _skip_ws(j)
                if j < n and raw_flow[j] == ",":
                    j = _skip_ws(j + 1)
            if j < n and raw_flow[j] == "}":
                j += 1
            out_parts.append("}")
            return "".join(out_parts), j
        if ch == "[":
            out_parts = ["["]
            j = _skip_ws(pos + 1)
            first = True
            while j < n and raw_flow[j] != "]":
                if raw_flow[j] == ",":
                    j = _skip_ws(j + 1)
                    continue
                if not first:
                    out_parts.append(", ")
                first = False
                item_red, j = _redact_node(j, dotted)
                out_parts.append(item_red)
                j = _skip_ws(j)
                if j < n and raw_flow[j] == ",":
                    j = _skip_ws(j + 1)
            if j < n and raw_flow[j] == "]":
                j += 1
            out_parts.append("]")
            return "".join(out_parts), j
        return _skip_value(pos)

    redacted, _ = _redact_node(0, parent_dotted)
    return redacted


def _yaml_collect_scalar_list_preview(lines: list[str], start_idx: int, parent_indent: int) -> tuple[list[str], int]:
    """Preview items if the following lines form a simple scalar block sequence."""
    items: list[str] = []
    last_idx = start_idx - 1
    n = len(lines)
    seq_indent: int | None = None
    for j in range(start_idx, n):
        raw = lines[j]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped in ("---", "...") or stripped.startswith(("--- ", "---\t", "... ", "...\t")):
            break
        indent = len(raw) - len(raw.lstrip(" "))
        if seq_indent is None:
            if indent < parent_indent or not (stripped == "-" or stripped.startswith(("- ", "-\t"))):
                break
            seq_indent = indent
        else:
            if indent < seq_indent:
                break
            if indent > seq_indent:
                last_idx = j
                continue
            if not (stripped == "-" or stripped.startswith(("- ", "-\t"))):
                break
        item_rest = _yaml_strip_inline_comment(stripped[1:].strip())
        _, clean = _yaml_strip_anchor_and_tag(item_rest)
        if clean:
            items.append(clean)
        last_idx = j
        if len(items) >= 8:
            # Continue scanning only for end line up to reasonable bound
            continue
    return items, last_idx


def _parse_yaml(ctx: _FileCtx, text: str) -> None:
    lines = text.split("\n")
    n = len(lines)
    stack: list[_YamlScope] = []
    pending_docs: list[str] = []
    anchors: dict[str, str] = {}  # anchor_name -> symbol key (per YAML document)
    # Pending aliases within current document (resolved at doc boundary or immediately if already defined)
    pending_aliases: list[tuple[str, str | None, int, int, int]] = []

    last_content_end: tuple[int, int] = (1, 1)
    # Track simple scalar list variable whose children are plain `- scalar` lines
    active_scalar_seq: tuple[int, str, str, str | None] | None = None  # (parent_indent, key_name, dotted, sym_key)

    def _pop_to_indent(indent: int) -> None:
        while stack and stack[-1].indent >= indent:
            popped = stack.pop()
            ctx.update_symbol_end(popped.sym_key, last_content_end)

    def _flush_doc() -> None:
        while stack:
            popped = stack.pop()
            ctx.update_symbol_end(popped.sym_key, last_content_end)
        for alias_name, src_key, line_no, sc, ec in pending_aliases:
            dst_key = anchors.get(alias_name)
            if not dst_key:
                continue
            ctx.data.occurrences.add(
                OccRec(
                    key=dst_key,
                    path=ctx.path,
                    start_line=line_no,
                    start_col=sc,
                    end_line=line_no,
                    end_col=ec,
                    role="reference",
                    enclosing_key=src_key,
                )
            )
            if src_key and src_key != dst_key:
                ctx.data.relationships.add(
                    RelRec(
                        "uses",
                        src_key=src_key,
                        dst_key=dst_key,
                        site_path=ctx.path,
                        site_line=line_no,
                        site_col=sc,
                    )
                )
        pending_aliases.clear()
        anchors.clear()
        pending_docs.clear()

    def _record_aliases(val_text: str, val_col: int, line_no: int, src_key: str | None) -> None:
        for alias_name, sc, ec in _yaml_extract_aliases(val_text, val_col):
            pending_aliases.append((alias_name, src_key, line_no, sc, ec))

    def _nearest_sym_key() -> str | None:
        for sc in reversed(stack):
            if sc.sym_key:
                return sc.sym_key
        return None

    i = 0
    while i < n:
        raw = lines[i]
        line_no = i + 1
        stripped = raw.strip()

        # Blank line resets pending doc comments
        if not stripped:
            pending_docs.clear()
            i += 1
            continue

        # Full-line comment
        if stripped.startswith("#"):
            cmt = stripped[1:]
            if cmt.startswith(" "):
                cmt = cmt[1:]
            pending_docs.append(cmt)
            i += 1
            continue

        # Document boundary markers
        if stripped in ("---", "...") or stripped.startswith(("--- ", "---\t", "... ", "...\t")):
            _flush_doc()
            active_scalar_seq = None
            i += 1
            continue

        # Leading whitespace (handles both spaces and tabs for exact column coordinates)
        leading_ws = len(raw) - len(raw.lstrip(" \t"))
        stripped = raw[leading_ws:].rstrip()
        indent = len(raw) - len(raw.lstrip(" "))
        base_col = leading_ws + 1
        line_end = (line_no, len(raw.rstrip()) + 1)

        # If we're inside a scalar sequence (like `ports:\n  - 80\n  - 443`), check if this line continues it
        if active_scalar_seq is not None:
            seq_parent_indent, seq_key_name, seq_dotted, seq_sym_key = active_scalar_seq
            if indent >= seq_parent_indent and (stripped == "-" or stripped.startswith(("- ", "-\t"))):
                item_body = stripped[1:].lstrip(" \t")
                item_col = base_col + (len(stripped) - len(item_body))
                item_no_cmt = _yaml_strip_inline_comment(item_body)
                item_anchor, item_clean = _yaml_strip_anchor_and_tag(item_no_cmt)
                if item_anchor and seq_sym_key:
                    anchors[item_anchor] = seq_sym_key
                _record_aliases(item_body, item_col, line_no, seq_sym_key or _nearest_sym_key())
                if item_clean and not item_clean.startswith("*"):
                    if item_clean.startswith(("[", "{")):
                        _yaml_scan_flow_strings(ctx, item_clean, line_no, seq_key_name, seq_dotted)
                    else:
                        ctx.scan_string_refs(_yaml_unquote(item_clean), line_no, key_name=seq_key_name, dotted=seq_dotted)
                last_content_end = line_end
                ctx.update_symbol_end(seq_sym_key, line_end)
                pending_docs.clear()
                i += 1
                continue
            elif indent > seq_parent_indent:
                # Continuation line of a multiline scalar list element
                ctx.scan_string_refs(_yaml_unquote(_yaml_strip_inline_comment(stripped)), line_no, key_name=seq_key_name, dotted=seq_dotted)
                last_content_end = line_end
                ctx.update_symbol_end(seq_sym_key, line_end)
                i += 1
                continue
            else:
                active_scalar_seq = None

        # List item: `- ...`
        is_list_dash = stripped == "-" or stripped.startswith(("- ", "-\t"))
        if is_list_dash:
            # Pop scopes strictly deeper than this list dash, or sibling list items at same/deeper indent
            while stack and (
                stack[-1].indent > indent or (stack[-1].is_list_item and stack[-1].indent >= indent)
            ):
                popped = stack.pop()
                ctx.update_symbol_end(popped.sym_key, last_content_end)

            after_dash = stripped[1:]
            ws_after = len(after_dash) - len(after_dash.lstrip(" \t"))
            item_content = after_dash[ws_after:]
            item_indent = indent + 1 + ws_after
            item_col = item_indent + 1

            # Check for anchor directly after dash: `- &anchor ...`
            dash_anchor: str | None = None
            if item_content.startswith("&"):
                m_anc = _YAML_ANCHOR_RE.match(item_content)
                if m_anc:
                    dash_anchor = m_anc.group(1)
                    rem = item_content[m_anc.end() :]
                    rem_ws = len(rem) - len(rem.lstrip(" \t"))
                    item_content = rem[rem_ws:]
                    item_indent += m_anc.end() + rem_ws
                    item_col = item_indent + 1

            kv = _yaml_split_key_value(item_content, item_col) if item_content else None
            if kv is not None:
                key_name, k_sc, k_ec, val_raw, val_col = kv
                val_no_cmt = _yaml_strip_inline_comment(val_raw)
                val_anchor, val_clean = _yaml_strip_anchor_and_tag(val_no_cmt)
                doc = _clean_doc(pending_docs)
                pending_docs.clear()

                parent_scope = stack[-1] if stack else None
                parent_dotted = parent_scope.dotted if parent_scope else ""
                parent_key = parent_scope.sym_key if parent_scope else None
                parent_depth = parent_scope.depth if parent_scope else 0

                # Named list item (`- name: foo` / `- id: bar`) becomes a namespace section for this item!
                if (
                    key_name in ("name", "id")
                    and val_clean
                    and not val_clean.startswith(("*", "{", "["))
                    and not _YAML_BLOCK_SCALAR_RE.match(val_clean)
                ):
                    item_label = _yaml_unquote(val_clean)
                    seg = _sanitize_key_segment(item_label)
                    dotted = f"{parent_dotted}.{seg}" if parent_dotted else seg
                    depth = parent_depth + 1
                    # Highlight the item name value on the line
                    clean_off = val_raw.find(val_clean)
                    val_unq_start = val_col + (clean_off if clean_off >= 0 else 0)
                    if val_clean.startswith(('"', "'")):
                        val_unq_start += 1
                    skey = ctx.emit_symbol(
                        dotted=dotted,
                        sym_name=item_label,
                        kind="namespace",
                        start=(line_no, indent + 1),
                        end=line_end,
                        name_line=line_no,
                        name_start_col=val_unq_start,
                        name_end_col=val_unq_start + max(1, len(item_label)),
                        parent_key=parent_key,
                        signature=f"- {key_name}: {item_label}",
                        documentation=doc,
                        depth=depth,
                    )
                    item_scope_key = skey or parent_key
                    if dash_anchor and item_scope_key:
                        anchors[dash_anchor] = item_scope_key
                    if val_anchor and item_scope_key:
                        anchors[val_anchor] = item_scope_key
                    stack.append(
                        _YamlScope(
                            indent=indent,
                            dotted=dotted,
                            sym_key=skey,
                            depth=depth,
                            is_list_item=True,
                        )
                    )
                    last_content_end = line_end
                    i += 1
                    continue

                # Unnamed list item mapping (`- host: db1`): push anonymous list scope & process its first key
                stack.append(
                    _YamlScope(
                        indent=indent,
                        dotted=parent_dotted,
                        sym_key=parent_key,
                        depth=parent_depth,
                        is_list_item=True,
                    )
                )
                # Fall through to handle `key_name: val_raw` as a mapping entry at `item_indent`
                effective_indent = item_indent
                effective_kv = (key_name, k_sc, k_ec, val_raw, val_col)
                extra_anchor = dash_anchor
                doc_for_entry = doc
            else:
                # Plain scalar / alias list item under a section
                pending_docs.clear()
                enclosing_key = _nearest_sym_key()
                if dash_anchor and enclosing_key:
                    anchors[dash_anchor] = enclosing_key
                _record_aliases(item_content, item_col, line_no, enclosing_key)
                clean_item = _yaml_strip_inline_comment(item_content)
                if clean_item and not clean_item.startswith("*"):
                    parent_dotted = stack[-1].dotted if stack else ""
                    parent_name = parent_dotted.rsplit(".", 1)[-1] if parent_dotted else ""
                    if clean_item.startswith(("[", "{")):
                        _yaml_scan_flow_strings(ctx, clean_item, line_no, parent_name, parent_dotted)
                    else:
                        ctx.scan_string_refs(_yaml_unquote(clean_item), line_no, key_name=parent_name, dotted=parent_dotted)
                last_content_end = line_end
                i += 1
                continue
        else:
            # Regular mapping line (not starting with `- `)
            kv = _yaml_split_key_value(stripped, base_col)
            if kv is None:
                # Continuation / plain scalar / alias line
                enclosing_key = _nearest_sym_key()
                _record_aliases(stripped, base_col, line_no, enclosing_key)
                parent_dotted = stack[-1].dotted if stack else ""
                parent_name = parent_dotted.rsplit(".", 1)[-1] if parent_dotted else ""
                ctx.scan_string_refs(_yaml_unquote(_yaml_strip_inline_comment(stripped)), line_no, key_name=parent_name, dotted=parent_dotted)
                last_content_end = line_end
                pending_docs.clear()
                i += 1
                continue
            _pop_to_indent(indent)
            effective_indent = indent
            effective_kv = kv
            extra_anchor = None
            doc_for_entry = _clean_doc(pending_docs)
            pending_docs.clear()

        # Process mapping entry `key_name: val_raw` at `effective_indent`
        key_name, k_sc, k_ec, val_raw, val_col = effective_kv
        val_no_cmt = _yaml_strip_inline_comment(val_raw)
        val_anchor, val_clean = _yaml_strip_anchor_and_tag(val_no_cmt)

        parent_scope = stack[-1] if stack else None
        parent_dotted = parent_scope.dotted if parent_scope else ""
        parent_key = parent_scope.sym_key if parent_scope else None
        parent_depth = parent_scope.depth if parent_scope else 0

        # YAML merge key `<<: *alias` or `<<: [*a, *b]`
        if key_name == "<<":
            _record_aliases(val_raw, val_col, line_no, parent_key or _nearest_sym_key())
            last_content_end = line_end
            if parent_key:
                ctx.update_symbol_end(parent_key, line_end)
            i += 1
            continue

        dotted = f"{parent_dotted}.{key_name}" if parent_dotted else key_name
        depth = parent_depth + 1

        # Case 1: Block scalar (`|`, `>`, `|-`, `>+`, ...)
        if _YAML_BLOCK_SCALAR_RE.match(val_clean):
            block_lines: list[str] = []
            block_start_line = line_no + 1
            block_end = line_end
            j = i + 1
            while j < n:
                braw = lines[j]
                if not braw.strip():
                    block_lines.append("")
                    j += 1
                    continue
                bindent = len(braw) - len(braw.lstrip(" "))
                if bindent <= effective_indent:
                    break
                block_lines.append(braw[bindent:])
                block_end = (j + 1, len(braw.rstrip()) + 1)
                j += 1
            first_non_empty = next((ln.strip() for ln in block_lines if ln.strip()), "")
            preview = _format_scalar_preview(first_non_empty) if first_non_empty else '""'
            sig = _format_signature(key_name, preview, dotted)
            skey = ctx.emit_symbol(
                dotted=dotted,
                sym_name=key_name,
                kind="variable",
                start=(line_no, effective_indent + 1),
                end=block_end,
                name_line=line_no,
                name_start_col=k_sc,
                name_end_col=k_ec,
                parent_key=parent_key,
                signature=sig,
                documentation=doc_for_entry,
                depth=depth,
            )
            anchor_target = skey or parent_key or _nearest_sym_key()
            if extra_anchor and anchor_target:
                anchors[extra_anchor] = anchor_target
            if val_anchor and anchor_target:
                anchors[val_anchor] = anchor_target
            # Scan block scalar lines for cross-file script/config refs
            if block_lines:
                ctx.scan_string_refs("\n".join(block_lines), block_start_line, key_name=key_name, dotted=dotted)
            last_content_end = block_end
            if parent_key:
                ctx.update_symbol_end(parent_key, block_end)
            i = j
            continue

        # Case 2: Empty inline value -> look ahead to decide namespace section vs scalar sequence vs null
        if not val_clean:
            nxt = _yaml_peek_next_meaningful(lines, i + 1)
            is_child_block = False
            is_scalar_seq = False
            if nxt is not None:
                nxt_idx, nxt_indent, nxt_stripped = nxt
                nxt_is_dash = nxt_stripped == "-" or nxt_stripped.startswith(("- ", "-\t"))
                if nxt_indent > effective_indent:
                    is_child_block = True
                elif nxt_indent == effective_indent and nxt_is_dash:
                    is_child_block = True

                if is_child_block and nxt_is_dash:
                    # Check whether list items are structured mappings (`- key: val`) or plain scalars
                    after_d = nxt_stripped[1:].lstrip(" \t")
                    if after_d.startswith("&"):
                        m_a = _YAML_ANCHOR_RE.match(after_d)
                        if m_a:
                            after_d = after_d[m_a.end() :].lstrip(" \t")
                    if _yaml_split_key_value(after_d, 1) is None and after_d != "":
                        is_scalar_seq = True

            if is_child_block and not is_scalar_seq:
                skey = ctx.emit_symbol(
                    dotted=dotted,
                    sym_name=key_name,
                    kind="namespace",
                    start=(line_no, effective_indent + 1),
                    end=line_end,
                    name_line=line_no,
                    name_start_col=k_sc,
                    name_end_col=k_ec,
                    parent_key=parent_key,
                    signature=f"{key_name}:",
                    documentation=doc_for_entry,
                    depth=depth,
                )
                anchor_target = skey or parent_key or _nearest_sym_key()
                if extra_anchor and anchor_target:
                    anchors[extra_anchor] = anchor_target
                if val_anchor and anchor_target:
                    anchors[val_anchor] = anchor_target
                stack.append(
                    _YamlScope(
                        indent=effective_indent,
                        dotted=dotted,
                        sym_key=skey,
                        depth=depth,
                        is_list_item=False,
                    )
                )
                last_content_end = line_end
                i += 1
                continue

            if is_scalar_seq:
                seq_items, _ = _yaml_collect_scalar_list_preview(lines, i + 1, effective_indent)
                preview_items = [
                    '"<redacted>"'
                    if _is_secret_key(key_name, dotted)
                    else (_yaml_redact_flow(it, dotted) if it.lstrip().startswith(("{", "[")) else it)
                    for it in seq_items[:6]
                ]
                suffix = ", ..." if len(seq_items) > 6 else ""
                preview = "[" + ", ".join(preview_items) + suffix + "]"
                sig = _format_signature(key_name, preview, dotted)
                skey = ctx.emit_symbol(
                    dotted=dotted,
                    sym_name=key_name,
                    kind="variable",
                    start=(line_no, effective_indent + 1),
                    end=line_end,
                    name_line=line_no,
                    name_start_col=k_sc,
                    name_end_col=k_ec,
                    parent_key=parent_key,
                    signature=sig,
                    documentation=doc_for_entry,
                    depth=depth,
                )
                anchor_target = skey or parent_key or _nearest_sym_key()
                if extra_anchor and anchor_target:
                    anchors[extra_anchor] = anchor_target
                if val_anchor and anchor_target:
                    anchors[val_anchor] = anchor_target
                active_scalar_seq = (effective_indent, key_name, dotted, skey)
                last_content_end = line_end
                if parent_key:
                    ctx.update_symbol_end(parent_key, line_end)
                i += 1
                continue

            # Empty/null value with no children
            sig = _format_signature(key_name, "null", dotted)
            skey = ctx.emit_symbol(
                dotted=dotted,
                sym_name=key_name,
                kind="variable",
                start=(line_no, effective_indent + 1),
                end=line_end,
                name_line=line_no,
                name_start_col=k_sc,
                name_end_col=k_ec,
                parent_key=parent_key,
                signature=sig,
                documentation=doc_for_entry,
                depth=depth,
            )
            anchor_target = skey or parent_key or _nearest_sym_key()
            if extra_anchor and anchor_target:
                anchors[extra_anchor] = anchor_target
            if val_anchor and anchor_target:
                anchors[val_anchor] = anchor_target
            last_content_end = line_end
            if parent_key:
                ctx.update_symbol_end(parent_key, line_end)
            i += 1
            continue

        # Case 3: Inline scalar, flow sequence/mapping, or alias
        # Handle multiline flow collection `[` or `{`
        val_end = line_end
        collected_flow = val_clean
        j = i + 1
        if val_clean[0] in ("[", "{"):
            open_ch = val_clean[0]
            close_ch = "]" if open_ch == "[" else "}"
            bal = val_clean.count(open_ch) - val_clean.count(close_ch)
            while bal > 0 and j < n:
                fraw = lines[j]
                fclean = _yaml_strip_inline_comment(fraw.strip())
                collected_flow += " " + fclean
                bal += fclean.count(open_ch) - fclean.count(close_ch)
                val_end = (j + 1, len(fraw.rstrip()) + 1)
                j += 1

        flow_preview = _yaml_redact_flow(collected_flow, dotted) if val_clean[0] in ("[", "{") else collected_flow
        preview = _truncate(_collapse_ws(flow_preview))
        sig = _format_signature(key_name, preview, dotted)
        skey = ctx.emit_symbol(
            dotted=dotted,
            sym_name=key_name,
            kind="variable",
            start=(line_no, effective_indent + 1),
            end=val_end,
            name_line=line_no,
            name_start_col=k_sc,
            name_end_col=k_ec,
            parent_key=parent_key,
            signature=sig,
            documentation=doc_for_entry,
            depth=depth,
        )
        anchor_target = skey or parent_key or _nearest_sym_key()
        if extra_anchor and anchor_target:
            anchors[extra_anchor] = anchor_target
        if val_anchor and anchor_target:
            anchors[val_anchor] = anchor_target

        alias_src = skey or parent_key or _nearest_sym_key()
        _record_aliases(val_raw, val_col, line_no, alias_src)
        for extra_idx in range(i + 1, j):
            eraw = lines[extra_idx]
            estripped = eraw.lstrip(" ")
            _record_aliases(estripped, (len(eraw) - len(estripped)) + 1, extra_idx + 1, alias_src)

        # Cross-file references
        if val_clean.startswith(("[", "{")):
            _yaml_scan_flow_strings(ctx, collected_flow, line_no, key_name, dotted)
        elif not val_clean.startswith("*"):
            ctx.scan_string_refs(_yaml_unquote(val_clean), line_no, key_name=key_name, dotted=dotted)

        last_content_end = val_end
        if parent_key:
            ctx.update_symbol_end(parent_key, val_end)
        i = j

    _flush_doc()


# ---------------------------------------------------------------------------
# Line-Preserving Secret Scalar Redaction (for Display / Rendered HTML Text)
# ---------------------------------------------------------------------------

_REDACTED_LITERAL = '"<redacted>"'
_TOML_ASSIGN_RE = re.compile(
    r'^([ \t]*)((?:(?:"(?:[^"\\]|\\.)*"|\'[^\']*\'|[A-Za-z0-9_-]+)'
    r'(?:[ \t]*\.[ \t]*(?:"(?:[^"\\]|\\.)*"|\'[^\']*\'|[A-Za-z0-9_-]+))*))'
    r'([ \t]*=[ \t]*)(.*)$'
)
_TOML_KEY_SEG_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'|([A-Za-z0-9_-]+)')
_YAML_MAP_RE = re.compile(
    r'^([ \t]*(?:-[ \t]+)*)'
    r'(?:'
    r'("(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\')([ \t]*:[ \t]*)'
    r'|([^:#\{\}\[\],\n\s][^:#\{\}\[\],\n]*?)([ \t]*:(?:[ \t]+|$))'
    r')(.*)$'
)
_YAML_META_PREFIX_RE = re.compile(r'^(?:(?:&[A-Za-z0-9_.-]+|![^\s]*)[ \t]+)+')


def _is_non_secret_scalar(val_str: str) -> bool:
    return val_str.strip().lower() in ("", "true", "false", "null", "~")


def _split_eol(raw_line: str) -> tuple[str, str]:
    if raw_line.endswith("\r\n"):
        return raw_line[:-2], "\r\n"
    if raw_line.endswith("\n"):
        return raw_line[:-1], "\n"
    if raw_line.endswith("\r"):
        return raw_line[:-1], "\r"
    return raw_line, ""


def _scan_quoted_end(s: str, start: int, allow_doubled_single: bool = False) -> int:
    """Given s[start] in ('\"', \"'\"), return index right after closing quote (or len(s))."""
    q = s[start]
    i = start + 1
    n = len(s)
    while i < n:
        ch = s[i]
        if q == '"' and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if q == "'" and allow_doubled_single and ch == "'" and i + 1 < n and s[i + 1] == "'":
            i += 2
            continue
        if ch == q:
            return i + 1
        i += 1
    return n


def _find_toml_ml_close(s: str, delim: str, start: int = 0) -> tuple[int, int] | None:
    """Return (close_start, close_end) for closing `\"\"\"` or `'''` on line `s`, else None."""
    i = start
    n = len(s)
    q = delim[0]
    while i < n:
        if q == '"' and s[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if s.startswith(delim, i):
            q_count = 0
            while i + q_count < n and s[i + q_count] == q:
                q_count += 1
            extra = min(2, max(0, q_count - 3))
            close_start = i + extra
            return close_start, close_start + 3
        i += 1
    return None


def _extract_toml_key_parts(raw_key: str) -> list[str]:
    parts: list[str] = []
    for m in _TOML_KEY_SEG_RE.finditer(raw_key):
        if m.group(1) is not None:
            parts.append(m.group(1))
        elif m.group(2) is not None:
            parts.append(m.group(2))
        elif m.group(3) is not None:
            parts.append(m.group(3))
    return parts


def _redact_toml_scalar_array(s: str, start: int) -> tuple[str, int]:
    """Redact scalar string/bare items inside a single-line TOML `[...]` starting at `start`."""
    n = len(s)
    out: list[str] = ["["]
    i = start + 1
    while i < n:
        ch = s[i]
        if ch == "]":
            out.append("]")
            return "".join(out), i + 1
        if ch in (" ", "\t", ","):
            out.append(ch)
            i += 1
            continue
        if ch == "#":
            out.append(s[i:])
            return "".join(out), n
        if ch in ('"', "'"):
            end = _scan_quoted_end(s, i)
            out.append(_REDACTED_LITERAL)
            i = end
            continue
        if ch == "{":
            # Nested inline table: let inline table redactor handle it
            sub, end = _redact_toml_inline_table(s, i)
            out.append(sub)
            i = end
            continue
        if ch == "[":
            sub, end = _redact_toml_scalar_array(s, i)
            out.append(sub)
            i = end
            continue
        j = i
        while j < n and s[j] not in (",", "]", "#"):
            j += 1
        raw_val = s[i:j]
        stripped = raw_val.strip()
        if _is_non_secret_scalar(stripped):
            out.append(raw_val)
        else:
            lead = raw_val[: len(raw_val) - len(raw_val.lstrip(" \t"))]
            trail = raw_val[len(raw_val.rstrip(" \t")) :]
            out.append(lead + _REDACTED_LITERAL + trail)
        i = j
    return "".join(out), n


def _redact_toml_inline_table(s: str, start: int = 0) -> tuple[str, int]:
    """Redact secret scalar values inside a single-line TOML `{ ... }` starting at `start`."""
    n = len(s)
    if start >= n or s[start] != "{":
        return s[start:], n
    out: list[str] = ["{"]
    i = start + 1
    while i < n:
        ch = s[i]
        if ch == "}":
            out.append("}")
            return "".join(out), i + 1
        if ch in (" ", "\t", ","):
            out.append(ch)
            i += 1
            continue
        if ch == "#":
            out.append(s[i:])
            return "".join(out), n
        # Read dotted key inside inline table
        key_start = i
        while i < n and s[i] not in ("=", "}", "#"):
            if s[i] in ('"', "'"):
                i = _scan_quoted_end(s, i)
            else:
                i += 1
        if i >= n or s[i] != "=":
            out.append(s[key_start:i])
            continue
        raw_key = s[key_start:i]
        kparts = _extract_toml_key_parts(raw_key)
        dotted = ".".join(kparts)
        leaf = kparts[-1] if kparts else ""
        secret = _is_secret_key(leaf, dotted)
        out.append(raw_key)
        out.append("=")
        i += 1
        while i < n and s[i] in (" ", "\t"):
            out.append(s[i])
            i += 1
        if i >= n:
            break
        vch = s[i]
        if vch == "{":
            sub, i = _redact_toml_inline_table(s, i)
            out.append(sub)
        elif vch == "[":
            if secret:
                sub, i = _redact_toml_scalar_array(s, i)
                out.append(sub)
            else:
                # Copy array while redacting any nested inline tables
                depth = 0
                j = i
                while j < n:
                    c2 = s[j]
                    if c2 in ('"', "'"):
                        end = _scan_quoted_end(s, j)
                        out.append(s[j:end])
                        j = end
                    elif c2 == "{":
                        sub, j = _redact_toml_inline_table(s, j)
                        out.append(sub)
                    else:
                        if c2 == "[":
                            depth += 1
                        elif c2 == "]":
                            depth -= 1
                        out.append(c2)
                        j += 1
                        if depth == 0:
                            break
                i = j
        elif vch in ('"', "'"):
            end = _scan_quoted_end(s, i)
            out.append(_REDACTED_LITERAL if secret else s[i:end])
            i = end
        else:
            j = i
            while j < n and s[j] not in (",", "}", "#"):
                j += 1
            raw_val = s[i:j]
            if secret and not _is_non_secret_scalar(raw_val):
                trail = raw_val[len(raw_val.rstrip(" \t")) :]
                out.append(_REDACTED_LITERAL + trail)
            else:
                out.append(raw_val)
            i = j
    return "".join(out), n


def _redact_toml_text(text: str) -> str:
    out_lines: list[str] = []
    in_ml_delim: str | None = None
    in_ml_secret = False

    for raw_line in text.splitlines(keepends=True):
        body, eol = _split_eol(raw_line)
        if in_ml_delim is not None:
            hit = _find_toml_ml_close(body, in_ml_delim, 0)
            if in_ml_secret:
                if hit is not None:
                    close_start, _ = hit
                    out_lines.append(body[close_start:] + eol)
                    in_ml_delim = None
                    in_ml_secret = False
                else:
                    out_lines.append(eol)
            else:
                if hit is not None:
                    in_ml_delim = None
                out_lines.append(body + eol)
            continue

        stripped = body.lstrip(" \t")
        if not stripped or stripped.startswith(("#", "[")):
            out_lines.append(body + eol)
            continue

        m = _TOML_ASSIGN_RE.match(body)
        if not m:
            out_lines.append(body + eol)
            continue

        indent, raw_key, eq_part, rhs = m.groups()
        kparts = _extract_toml_key_parts(raw_key)
        dotted = ".".join(kparts)
        leaf = kparts[-1] if kparts else ""
        secret = _is_secret_key(leaf, dotted)

        if rhs.startswith(('"""', "'''")):
            delim = rhs[:3]
            hit = _find_toml_ml_close(rhs, delim, 3)
            if hit is not None:
                _, close_end = hit
                if secret:
                    rhs = _REDACTED_LITERAL + rhs[close_end:]
            else:
                in_ml_delim = delim
                in_ml_secret = secret
                if secret:
                    rhs = f"{delim}<redacted>"
            out_lines.append(indent + raw_key + eq_part + rhs + eol)
            continue

        if rhs.startswith("{"):
            sub, end = _redact_toml_inline_table(rhs, 0)
            out_lines.append(indent + raw_key + eq_part + sub + rhs[end:] + eol)
            continue

        if rhs.startswith("["):
            if secret and "]" in rhs:
                sub, end = _redact_toml_scalar_array(rhs, 0)
                out_lines.append(indent + raw_key + eq_part + sub + rhs[end:] + eol)
            elif "{" in rhs:
                # Non-secret array containing inline tables on the same line
                parts_out: list[str] = []
                idx = 0
                rn = len(rhs)
                while idx < rn:
                    c2 = rhs[idx]
                    if c2 in ('"', "'"):
                        end = _scan_quoted_end(rhs, idx)
                        parts_out.append(rhs[idx:end])
                        idx = end
                    elif c2 == "#":
                        parts_out.append(rhs[idx:])
                        break
                    elif c2 == "{":
                        sub, idx = _redact_toml_inline_table(rhs, idx)
                        parts_out.append(sub)
                    else:
                        parts_out.append(c2)
                        idx += 1
                out_lines.append(indent + raw_key + eq_part + "".join(parts_out) + eol)
            else:
                out_lines.append(body + eol)
            continue

        if secret:
            if rhs.startswith(('"', "'")):
                end = _scan_quoted_end(rhs, 0)
                rhs = _REDACTED_LITERAL + rhs[end:]
            else:
                cmt_idx = rhs.find("#")
                val_part = rhs[:cmt_idx] if cmt_idx >= 0 else rhs
                cmt_part = rhs[cmt_idx:] if cmt_idx >= 0 else ""
                if not _is_non_secret_scalar(val_part):
                    trail = val_part[len(val_part.rstrip(" \t")) :]
                    rhs = _REDACTED_LITERAL + trail + cmt_part
        out_lines.append(indent + raw_key + eq_part + rhs + eol)

    return "".join(out_lines)


def _redact_json_text(text: str) -> str:
    out_lines: list[str] = []
    in_block_cmt = False

    for raw_line in text.splitlines(keepends=True):
        body, eol = _split_eol(raw_line)
        n = len(body)
        i = 0
        out: list[str] = []
        while i < n:
            if in_block_cmt:
                end_c = body.find("*/", i)
                if end_c < 0:
                    out.append(body[i:])
                    i = n
                else:
                    out.append(body[i : end_c + 2])
                    i = end_c + 2
                    in_block_cmt = False
                continue

            ch = body[i]
            if ch == "/" and i + 1 < n and body[i + 1] == "/":
                out.append(body[i:])
                break
            if ch == "/" and i + 1 < n and body[i + 1] == "*":
                end_c = body.find("*/", i + 2)
                if end_c < 0:
                    out.append(body[i:])
                    in_block_cmt = True
                    break
                out.append(body[i : end_c + 2])
                i = end_c + 2
                continue

            if ch == '"':
                str_end = _scan_quoted_end(body, i)
                j = str_end
                while j < n and body[j] in (" ", "\t"):
                    j += 1
                if j < n and body[j] == ":":
                    # Object member key — preserve exact key & colon columns
                    kname = body[i + 1 : str_end - 1] if str_end >= i + 2 else ""
                    secret = _is_secret_key(kname)
                    out.append(body[i : j + 1])
                    k = j + 1
                    while k < n and body[k] in (" ", "\t"):
                        out.append(body[k])
                        k += 1
                    if k >= n:
                        i = k
                        continue
                    vch = body[k]
                    if vch == '"':
                        v_end = _scan_quoted_end(body, k)
                        out.append(_REDACTED_LITERAL if secret else body[k:v_end])
                        i = v_end
                        continue
                    if vch in ("{", "["):
                        i = k
                        continue
                    if vch == "/":
                        i = k
                        continue
                    # Bare JSON scalar (number, true, false, null)
                    v_end = k
                    while v_end < n and body[v_end] not in (",", "}", "]", " ", "\t", "/"):
                        v_end += 1
                    raw_val = body[k:v_end]
                    if secret and not _is_non_secret_scalar(raw_val):
                        out.append(_REDACTED_LITERAL)
                    else:
                        out.append(raw_val)
                    i = v_end
                    continue
                out.append(body[i:str_end])
                i = str_end
                continue

            out.append(ch)
            i += 1

        out_lines.append("".join(out) + eol)

    return "".join(out_lines)


def _redact_yaml_flow(s: str) -> str:
    """Redact secret scalar values inside a single-line YAML flow mapping/sequence."""
    n = len(s)
    i = 0
    out: list[str] = []
    # Track container stack: '{' or '['
    stack: list[str] = []
    expect_key = False

    while i < n:
        ch = s[i]
        if ch in (" ", "\t"):
            out.append(ch)
            i += 1
            continue
        if ch == "#" and (i == 0 or s[i - 1] in (" ", "\t")):
            out.append(s[i:])
            break
        if ch == "{":
            out.append(ch)
            stack.append("{")
            expect_key = True
            i += 1
            continue
        if ch == "[":
            out.append(ch)
            stack.append("[")
            expect_key = False
            i += 1
            continue
        if ch in ("}", "]"):
            out.append(ch)
            if stack:
                stack.pop()
            expect_key = bool(stack and stack[-1] == "{")
            i += 1
            continue
        if ch == ",":
            out.append(ch)
            expect_key = bool(stack and stack[-1] == "{")
            i += 1
            continue

        if stack and stack[-1] == "{" and expect_key:
            key_start = i
            if ch in ('"', "'"):
                k_end = _scan_quoted_end(s, i, allow_doubled_single=True)
                raw_k = s[key_start:k_end]
                kname = raw_k[1:-1] if len(raw_k) >= 2 else raw_k
                j = k_end
            else:
                j = i
                while j < n and s[j] not in (":", ",", "}", "{", "[", "]"):
                    j += 1
                raw_k = s[key_start:j]
                kname = raw_k.strip()
            k_ws_end = j
            while k_ws_end < n and s[k_ws_end] in (" ", "\t"):
                k_ws_end += 1
            if k_ws_end < n and s[k_ws_end] == ":":
                secret = _is_secret_key(kname)
                out.append(s[key_start : k_ws_end + 1])
                v = k_ws_end + 1
                while v < n and s[v] in (" ", "\t"):
                    out.append(s[v])
                    v += 1
                expect_key = False
                if v >= n:
                    i = v
                    continue
                vch = s[v]
                if vch in ("{", "["):
                    i = v
                    continue
                if vch in ('"', "'"):
                    v_end = _scan_quoted_end(s, v, allow_doubled_single=True)
                    out.append(_REDACTED_LITERAL if secret else s[v:v_end])
                    i = v_end
                    continue
                v_end = v
                while v_end < n and s[v_end] not in (",", "}", "]"):
                    if s[v_end] == "#" and v_end > v and s[v_end - 1] in (" ", "\t"):
                        break
                    v_end += 1
                raw_val = s[v:v_end]
                val_s = raw_val.strip()
                if secret and not _is_non_secret_scalar(val_s) and not val_s.startswith("*"):
                    trail = raw_val[len(raw_val.rstrip(" \t")) :]
                    out.append(_REDACTED_LITERAL + trail)
                else:
                    out.append(raw_val)
                i = v_end
                continue
            out.append(s[key_start:k_ws_end])
            i = k_ws_end
            continue

        if ch in ('"', "'"):
            end = _scan_quoted_end(s, i, allow_doubled_single=True)
            out.append(s[i:end])
            i = end
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _redact_yaml_text(text: str) -> str:
    out_lines: list[str] = []
    block_indent: int | None = None
    block_secret = False

    for raw_line in text.splitlines(keepends=True):
        body, eol = _split_eol(raw_line)
        if block_indent is not None:
            if not body.strip():
                out_lines.append(body + eol)
                continue
            cur_indent = len(body) - len(body.lstrip(" "))
            if cur_indent > block_indent:
                if block_secret:
                    out_lines.append((" " * cur_indent) + "<redacted>" + eol)
                else:
                    out_lines.append(body + eol)
                continue
            block_indent = None
            block_secret = False

        stripped = body.lstrip(" \t")
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            out_lines.append(body + eol)
            continue

        m = _YAML_MAP_RE.match(body)
        if not m:
            if "{" in body:
                out_lines.append(_redact_yaml_flow(body) + eol)
            else:
                out_lines.append(body + eol)
            continue

        prefix = m.group(1)
        if m.group(2) is not None:
            raw_key = m.group(2)
            colon_part = m.group(3)
            kname = raw_key[1:-1] if len(raw_key) >= 2 else raw_key
        else:
            raw_key = m.group(4)
            colon_part = m.group(5)
            kname = raw_key.strip()
        rhs = m.group(6)

        if not rhs or rhs.startswith("#"):
            out_lines.append(body + eol)
            continue

        secret = _is_secret_key(kname)
        meta_m = _YAML_META_PREFIX_RE.match(rhs)
        meta_prefix = meta_m.group(0) if meta_m else ""
        val_rest = rhs[len(meta_prefix) :]

        val_no_cmt = re.split(r"[ \t]+#", val_rest, maxsplit=1)[0].strip()
        if _YAML_BLOCK_SCALAR_RE.match(val_no_cmt):
            block_indent = len(body) - len(body.lstrip(" "))
            block_secret = secret
            out_lines.append(body + eol)
            continue

        if val_rest.startswith(("{", "[")):
            redacted_flow = _redact_yaml_flow(val_rest)
            out_lines.append(prefix + raw_key + colon_part + meta_prefix + redacted_flow + eol)
            continue

        if secret:
            if val_rest.startswith(('"', "'")):
                q_end = _scan_quoted_end(val_rest, 0, allow_doubled_single=True)
                val_rest = _REDACTED_LITERAL + val_rest[q_end:]
            else:
                cmt_m = re.search(r"([ \t]+#.*)$", val_rest)
                val_part = val_rest[: cmt_m.start()] if cmt_m else val_rest
                cmt_part = cmt_m.group(1) if cmt_m else ""
                val_s = val_part.strip()
                if val_s and not _is_non_secret_scalar(val_s) and not val_s.startswith("*"):
                    trail = val_part[len(val_part.rstrip(" \t")) :]
                    val_rest = _REDACTED_LITERAL + trail + cmt_part
        out_lines.append(prefix + raw_key + colon_part + meta_prefix + val_rest + eol)

    return "".join(out_lines)


def redact_config_text(text: str, lang: str) -> str:
    """Line-preserving secret scalar redaction for TOML, JSON/JSONC, and YAML display text.

    Replaces scalar values of secret-looking keys (matching `_SECRET_KEY_RE`, sparing
    `author`/`authors` via `_NON_SECRET_AUTH_RE`) with `"<redacted>"`, while keeping exact
    line count and key start/end columns intact.
    """
    if not text:
        return text
    fmt = (lang or "").lower()
    if fmt == "toml":
        return _redact_toml_text(text)
    if fmt in ("json", "jsonc"):
        return _redact_json_text(text)
    if fmt in ("yaml", "yml"):
        return _redact_yaml_text(text)
    return text


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------


def run(repo: str, cfg, files: list[str], log=print) -> IndexData:
    """Index structured config files (TOML, JSON/JSONC, YAML) into IndexData."""
    data = IndexData(indexer="config-stdlib")
    repo_real = os.path.realpath(repo)

    for rel in files:
        p = rel.replace("\\", "/")
        fmt = _format_of(p, cfg)
        if fmt is None:
            continue

        abs_path = os.path.join(repo_real, p)
        try:
            with open(abs_path, "rb") as f:
                raw = f.read()
        except OSError as exc:
            data.warnings.append(f"{p}: failed to read ({exc})")
            continue

        data.paths.add(p)

        # Size safety guard (> 512 KB)
        if len(raw) > MAX_FILE_BYTES:
            data.warnings.append(
                f"{p}: skipped detailed config parsing (size {len(raw)} bytes > {MAX_FILE_BYTES})"
            )
            continue

        text = raw.decode("utf-8", "replace").replace("\r\n", "\n")

        # Minified safety guard (any line > 2500 chars)
        max_line_len = max((len(ln) for ln in text.split("\n")), default=0)
        if max_line_len > MAX_LINE_LEN:
            data.warnings.append(
                f"{p}: skipped detailed config parsing (minified line length {max_line_len} > {MAX_LINE_LEN})"
            )
            continue

        ctx = _FileCtx(repo_real, p, fmt, data)
        if fmt == "toml":
            _parse_toml(ctx, text)
        elif fmt == "json":
            _parse_json(ctx, text)
        elif fmt == "yaml":
            _parse_yaml(ctx, text)

    if log:
        log(
            f"config: {len(data.paths)} files, {len(data.symbols)} symbols, "
            f"{len(data.relationships)} relationships, {len(data.facts)} facts"
        )
    return data
