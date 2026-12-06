"""Stdlib tomllib Cargo workspace and Rust module-tree resolver."""

from __future__ import annotations

import glob as glob_mod
import os
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from typing import Any

from lantern.backends.rust.lexer import (
    Token,
    attr_is_cfg_test,
    attr_path_values,
    find_matching,
    iter_macro_body_slices,
    parse_attr_span,
    strip_raw,
    tokenize,
)

_TARGET_PRIORITY = {
    "lib": 0,
    "proc-macro": 1,
    "bin": 2,
    "example": 3,
    "bench": 4,
    "build": 5,
    "test": 6,
}

_ITEM_KEYWORDS = frozenset({
    "as",
    "async",
    "auto",
    "const",
    "crate",
    "default",
    "dyn",
    "else",
    "enum",
    "extern",
    "fn",
    "for",
    "if",
    "impl",
    "in",
    "let",
    "loop",
    "match",
    "mod",
    "move",
    "mut",
    "pub",
    "ref",
    "return",
    "self",
    "Self",
    "static",
    "struct",
    "super",
    "trait",
    "type",
    "union",
    "unsafe",
    "use",
    "where",
    "while",
})

_MAX_MACRO_DEPTH = 8


@dataclass
class CrateTarget:
    name: str  # normalized Rust crate ident ('-' -> '_')
    kind: str  # "lib", "proc-macro", "bin", "test", "example", "bench", "build"
    root_path: str  # repo-relative posix path e.g. "crates/foo/src/lib.rs"
    edition: str  # e.g. "2021"
    crate_dir: str  # repo-relative dir of Cargo.toml ("" for repo root)
    is_proc_macro: bool = False


@dataclass
class CrateInfo:
    name: str  # normalized package/lib crate name ('-' -> '_')
    package_name: str  # raw Cargo.toml [package].name
    root_dir: str  # repo-relative dir containing Cargo.toml ("" for root)
    manifest_path: str  # repo-relative path to Cargo.toml
    edition: str
    targets: list[CrateTarget] = field(default_factory=list)
    deps: dict[str, str] = field(default_factory=dict)  # local rust ident -> canonical crate name
    dev_deps: dict[str, str] = field(default_factory=dict)


@dataclass
class ModuleNode:
    path: str  # repo-relative path of the .rs file
    crate_name: str  # owning crate target's Rust ident
    mod_path: tuple[str, ...]  # () for crate root, ("foo", "bar") for foo::bar
    target_kind: str  # "lib", "proc-macro", "bin", "test", "example", "bench", "build", "orphan"
    is_test_scope: bool  # True if target_kind == "test" OR reached via #[cfg(test)] mod
    parent_path: str | None  # parent .rs file path if reached via `mod`, else None
    crate_root: str  # crate root .rs file path


@dataclass
class WorkspaceGraph:
    crates: list[CrateInfo] = field(default_factory=list)
    modules: dict[str, ModuleNode] = field(default_factory=dict)  # rs_path -> ModuleNode
    workspace_crates: set[str] = field(default_factory=set)  # normalized names of workspace lib/proc-macro crates
    mod_children: dict[str, list[tuple[str, str, bool]]] = field(default_factory=dict)
    crate_by_root: dict[str, CrateInfo] = field(default_factory=dict)  # target.root_path -> CrateInfo


def _norm_ident(name: str) -> str:
    return name.replace("-", "_")


def _join_rel(base: str, rel: str) -> str:
    rel_clean = rel.replace("\\", "/")
    if base:
        joined = posixpath.normpath(posixpath.join(base, rel_clean))
    else:
        joined = posixpath.normpath(rel_clean)
    if joined == ".":
        return ""
    return joined.removeprefix("./")


def _compile_cargo_glob(pattern: str) -> re.Pattern[str]:
    """Compile an anchored Cargo workspace glob pattern against repo-relative POSIX dirs."""
    pat = pattern.replace("\\", "/").strip()
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.rstrip("/")
    if not pat or pat == ".":
        return re.compile(r"\A\Z")

    out: list[str] = [r"\A"]
    i = 0
    n = len(pat)
    while i < n:
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[":
            close = pat.find("]", i + 1)
            if close != -1:
                cls = pat[i + 1 : close]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append("[" + cls + "]")
                i = close + 1
            else:
                out.append(re.escape("["))
                i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def _compile_exclude_patterns(patterns: list[str]) -> list[re.Pattern[str]]:
    compiled: list[re.Pattern[str]] = []
    for raw in patterns:
        if not isinstance(raw, str):
            continue
        p = raw.replace("\\", "/").strip()
        while p.startswith("./"):
            p = p[2:]
        p = p.rstrip("/")
        if not p:
            continue
        compiled.append(_compile_cargo_glob(p))
        if not p.endswith("/**"):
            compiled.append(_compile_cargo_glob(p + "/**"))
    return compiled


def _matches_any(rel_dir: str, patterns: list[re.Pattern[str]]) -> bool:
    return any(p.match(rel_dir) is not None for p in patterns)


def _read_manifest(repo: str, manifest_rel: str, warnings: list[str]) -> dict[str, Any] | None:
    full_path = os.path.join(repo, manifest_rel)
    if not os.path.isfile(full_path):
        return None
    try:
        with open(full_path, "rb") as fh:
            data = tomllib.load(fh)
        if not isinstance(data, dict):
            return None
        return data
    except (OSError, tomllib.TOMLDecodeError) as exc:
        warnings.append(f"Failed to parse {manifest_rel}: {exc}")
        return None


def _collect_deps(dep_table: Any, ws_deps: dict[str, Any], out: dict[str, str]) -> None:
    if not isinstance(dep_table, dict):
        return
    for raw_key, val in dep_table.items():
        if not isinstance(raw_key, str):
            continue
        local_ident = _norm_ident(raw_key)
        canonical = local_ident
        if isinstance(val, dict):
            pkg = val.get("package")
            if isinstance(pkg, str) and pkg:
                canonical = _norm_ident(pkg)
            elif val.get("workspace"):
                ws_entry = ws_deps.get(raw_key)
                if isinstance(ws_entry, dict):
                    ws_pkg = ws_entry.get("package")
                    if isinstance(ws_pkg, str) and ws_pkg:
                        canonical = _norm_ident(ws_pkg)
        out[local_ident] = canonical


def _discover_manifests(
    repo: str,
    rs_files: list[str],
    warnings: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Discover Cargo.toml manifests and workspace tables across the repo.

    Returns (manifests_by_dir, workspaces_by_dir), keyed by repo-relative dir ("" for root).
    """
    manifests: dict[str, dict[str, Any]] = {}
    workspaces: dict[str, dict[str, Any]] = {}

    root_data = _read_manifest(repo, "Cargo.toml", warnings)
    root_excludes: list[re.Pattern[str]] = []
    root_member_globs: list[str] = []

    if root_data is not None:
        manifests[""] = root_data
        ws = root_data.get("workspace")
        if isinstance(ws, dict):
            workspaces[""] = ws
            raw_excl = ws.get("exclude")
            if isinstance(raw_excl, list):
                root_excludes = _compile_exclude_patterns(raw_excl)
            raw_members = ws.get("members")
            if isinstance(raw_members, list) and raw_members:
                root_member_globs = [m for m in raw_members if isinstance(m, str)]
            else:
                raw_default = ws.get("default-members")
                if isinstance(raw_default, list):
                    root_member_globs = [m for m in raw_default if isinstance(m, str)]

    candidate_dirs: set[str] = set()

    # 1. Expand root workspace.members globs (supports exact dirs, '*', and '**')
    for pattern in root_member_globs:
        pat = pattern.replace("\\", "/").strip()
        while pat.startswith("./"):
            pat = pat[2:]
        pat = pat.rstrip("/")
        if not pat or pat == ".":
            candidate_dirs.add("")
            continue
        if any(ch in pat for ch in "*?["):
            abs_pat = os.path.join(repo, pat, "Cargo.toml")
            for match in glob_mod.glob(abs_pat, recursive=True):
                rel = os.path.relpath(os.path.dirname(match), repo).replace("\\", "/")
                if rel == ".":
                    rel = ""
                parts = rel.split("/") if rel else []
                if "target" in parts or ".git" in parts:
                    continue
                candidate_dirs.add(rel)
        else:
            if os.path.isfile(os.path.join(repo, pat, "Cargo.toml")):
                candidate_dirs.add(pat)

    # 2. Collect Cargo.toml files in ancestor dirs of all rs_files (catches nested sub-workspaces)
    checked_dirs: set[str] = {""}
    for rs_path in rs_files:
        cur = posixpath.dirname(rs_path)
        while cur and cur not in checked_dirs:
            checked_dirs.add(cur)
            if os.path.isfile(os.path.join(repo, cur, "Cargo.toml")):
                candidate_dirs.add(cur)
            cur = posixpath.dirname(cur)

    # Filter excluded dirs and load manifests
    for rel_dir in sorted(candidate_dirs):
        if rel_dir in manifests:
            continue
        if rel_dir and _matches_any(rel_dir, root_excludes):
            continue
        manifest_rel = _join_rel(rel_dir, "Cargo.toml")
        data = _read_manifest(repo, manifest_rel, warnings)
        if data is None:
            continue
        manifests[rel_dir] = data
        ws = data.get("workspace")
        if isinstance(ws, dict):
            workspaces[rel_dir] = ws

    # Respect excludes declared in nested sub-workspaces
    nested_excludes: list[tuple[str, list[re.Pattern[str]]]] = []
    for ws_dir, ws in workspaces.items():
        if not ws_dir:
            continue
        raw_excl = ws.get("exclude")
        if isinstance(raw_excl, list) and raw_excl:
            nested_excludes.append((ws_dir, _compile_exclude_patterns(raw_excl)))

    if nested_excludes:
        to_drop: list[str] = []
        for rel_dir in manifests:
            for ws_dir, pats in nested_excludes:
                prefix = ws_dir + "/"
                if rel_dir.startswith(prefix):
                    sub_rel = rel_dir[len(prefix) :]
                    if _matches_any(sub_rel, pats):
                        to_drop.append(rel_dir)
                        break
        for rel_dir in to_drop:
            manifests.pop(rel_dir, None)
            workspaces.pop(rel_dir, None)

    return manifests, workspaces


def _enclosing_workspace(
    crate_dir: str,
    workspaces: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    cur = crate_dir
    while True:
        if cur in workspaces:
            return workspaces[cur]
        if not cur:
            break
        cur = posixpath.dirname(cur)
    return {}


def _index_rs_by_dir(rs_files: list[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Index .rs files by direct parent directory and subdirectories containing main.rs."""
    direct_rs: dict[str, list[str]] = {}
    subdir_mains: dict[str, list[str]] = {}
    for p in sorted(rs_files):
        parent = posixpath.dirname(p)
        direct_rs.setdefault(parent, []).append(p)
        if posixpath.basename(p) == "main.rs" and parent:
            grand = posixpath.dirname(parent)
            subdir_mains.setdefault(grand, []).append(p)
    return direct_rs, subdir_mains


def _parse_crate(
    crate_dir: str,
    data: dict[str, Any],
    ws: dict[str, Any],
    rs_set: set[str],
    direct_rs: dict[str, list[str]],
    subdir_mains: dict[str, list[str]],
    warnings: list[str],
) -> CrateInfo | None:
    pkg = data.get("package")
    if not isinstance(pkg, dict):
        return None

    manifest_path = _join_rel(crate_dir, "Cargo.toml")
    package_name = pkg.get("name")
    if not isinstance(package_name, str) or not package_name:
        warnings.append(f"Missing [package].name in {manifest_path}")
        return None

    ws_pkg = ws.get("package") if isinstance(ws.get("package"), dict) else {}
    ws_deps = ws.get("dependencies") if isinstance(ws.get("dependencies"), dict) else {}

    raw_edition = pkg.get("edition")
    if isinstance(raw_edition, dict) and raw_edition.get("workspace"):
        ws_ed = ws_pkg.get("edition")
        edition = ws_ed if isinstance(ws_ed, str) else "2021"
    elif isinstance(raw_edition, str):
        edition = raw_edition
    else:
        edition = "2021"

    norm_pkg_name = _norm_ident(package_name)

    lib_tbl = data.get("lib") if isinstance(data.get("lib"), dict) else {}
    raw_lib_name = lib_tbl.get("name")
    lib_name = _norm_ident(raw_lib_name) if isinstance(raw_lib_name, str) and raw_lib_name else norm_pkg_name

    crate = CrateInfo(
        name=lib_name,
        package_name=package_name,
        root_dir=crate_dir,
        manifest_path=manifest_path,
        edition=edition,
    )

    # Dependencies
    _collect_deps(data.get("dependencies"), ws_deps, crate.deps)
    _collect_deps(data.get("build-dependencies"), ws_deps, crate.deps)
    _collect_deps(data.get("dev-dependencies"), ws_deps, crate.dev_deps)

    target_cfgs = data.get("target")
    if isinstance(target_cfgs, dict):
        for cfg_val in target_cfgs.values():
            if isinstance(cfg_val, dict):
                _collect_deps(cfg_val.get("dependencies"), ws_deps, crate.deps)
                _collect_deps(cfg_val.get("build-dependencies"), ws_deps, crate.deps)
                _collect_deps(cfg_val.get("dev-dependencies"), ws_deps, crate.dev_deps)

    def _target_edition(entry: dict[str, Any]) -> str:
        t_ed = entry.get("edition")
        return t_ed if isinstance(t_ed, str) else edition

    # [lib]
    is_proc_macro = bool(lib_tbl.get("proc-macro") or lib_tbl.get("proc_macro"))
    raw_lib_path = lib_tbl.get("path")
    lib_rel = raw_lib_path if isinstance(raw_lib_path, str) else "src/lib.rs"
    lib_path = _join_rel(crate_dir, lib_rel)
    if lib_path in rs_set:
        crate.targets.append(
            CrateTarget(
                name=lib_name,
                kind="proc-macro" if is_proc_macro else "lib",
                root_path=lib_path,
                edition=_target_edition(lib_tbl),
                crate_dir=crate_dir,
                is_proc_macro=is_proc_macro,
            )
        )

    # [[bin]]
    seen_bins: set[str] = set()
    raw_bins = data.get("bin")
    if isinstance(raw_bins, list):
        for entry in raw_bins:
            if not isinstance(entry, dict):
                continue
            b_name = entry.get("name") if isinstance(entry.get("name"), str) else ""
            b_path_rel = entry.get("path") if isinstance(entry.get("path"), str) else None
            b_path: str | None = None
            if b_path_rel:
                b_path = _join_rel(crate_dir, b_path_rel)
            elif b_name:
                candidates = [
                    _join_rel(crate_dir, f"src/bin/{b_name}.rs"),
                    _join_rel(crate_dir, f"src/bin/{b_name}/main.rs"),
                ]
                if b_name == package_name or _norm_ident(b_name) == norm_pkg_name:
                    candidates.append(_join_rel(crate_dir, "src/main.rs"))
                for cand in candidates:
                    if cand in rs_set:
                        b_path = cand
                        break
            if b_path and b_path in rs_set and b_path not in seen_bins:
                seen_bins.add(b_path)
                stem = posixpath.basename(b_path)[:-3]
                t_name = _norm_ident(b_name) if b_name else _norm_ident(stem)
                crate.targets.append(
                    CrateTarget(
                        name=t_name,
                        kind="bin",
                        root_path=b_path,
                        edition=_target_edition(entry),
                        crate_dir=crate_dir,
                    )
                )

    if pkg.get("autobins") is not False:
        main_rs = _join_rel(crate_dir, "src/main.rs")
        if main_rs in rs_set and main_rs not in seen_bins:
            seen_bins.add(main_rs)
            crate.targets.append(
                CrateTarget(
                    name=norm_pkg_name,
                    kind="bin",
                    root_path=main_rs,
                    edition=edition,
                    crate_dir=crate_dir,
                )
            )
        bin_dir = _join_rel(crate_dir, "src/bin")
        for p in direct_rs.get(bin_dir, ()):
            if p not in seen_bins:
                seen_bins.add(p)
                stem = posixpath.basename(p)[:-3]
                crate.targets.append(
                    CrateTarget(
                        name=_norm_ident(stem),
                        kind="bin",
                        root_path=p,
                        edition=edition,
                        crate_dir=crate_dir,
                    )
                )
        for p in subdir_mains.get(bin_dir, ()):
            if p not in seen_bins:
                seen_bins.add(p)
                sub_name = posixpath.basename(posixpath.dirname(p))
                crate.targets.append(
                    CrateTarget(
                        name=_norm_ident(sub_name),
                        kind="bin",
                        root_path=p,
                        edition=edition,
                        crate_dir=crate_dir,
                    )
                )

    # Helper for [[test]], [[example]], [[bench]]
    def _discover_dir_targets(
        toml_key: str,
        auto_key: str,
        kind: str,
        subdir: str,
    ) -> None:
        seen: set[str] = set()
        raw_list = data.get(toml_key)
        if isinstance(raw_list, list):
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                t_name = entry.get("name") if isinstance(entry.get("name"), str) else ""
                t_path_rel = entry.get("path") if isinstance(entry.get("path"), str) else None
                t_path: str | None = None
                if t_path_rel:
                    t_path = _join_rel(crate_dir, t_path_rel)
                elif t_name:
                    for cand in (
                        _join_rel(crate_dir, f"{subdir}/{t_name}.rs"),
                        _join_rel(crate_dir, f"{subdir}/{t_name}/main.rs"),
                    ):
                        if cand in rs_set:
                            t_path = cand
                            break
                if t_path and t_path in rs_set and t_path not in seen:
                    seen.add(t_path)
                    stem = posixpath.basename(t_path)[:-3]
                    name = _norm_ident(t_name) if t_name else _norm_ident(stem)
                    crate.targets.append(
                        CrateTarget(
                            name=name,
                            kind=kind,
                            root_path=t_path,
                            edition=_target_edition(entry),
                            crate_dir=crate_dir,
                        )
                    )

        if pkg.get(auto_key) is not False:
            target_dir = _join_rel(crate_dir, subdir)
            for p in direct_rs.get(target_dir, ()):
                if p not in seen:
                    seen.add(p)
                    stem = posixpath.basename(p)[:-3]
                    crate.targets.append(
                        CrateTarget(
                            name=_norm_ident(stem),
                            kind=kind,
                            root_path=p,
                            edition=edition,
                            crate_dir=crate_dir,
                        )
                    )
            for p in subdir_mains.get(target_dir, ()):
                if p not in seen:
                    seen.add(p)
                    sub_name = posixpath.basename(posixpath.dirname(p))
                    crate.targets.append(
                        CrateTarget(
                            name=_norm_ident(sub_name),
                            kind=kind,
                            root_path=p,
                            edition=edition,
                            crate_dir=crate_dir,
                        )
                    )

    _discover_dir_targets("test", "autotests", "test", "tests")
    _discover_dir_targets("example", "autoexamples", "example", "examples")
    _discover_dir_targets("bench", "autobenches", "bench", "benches")

    # Build script
    pkg_build = pkg.get("build")
    if pkg_build is not False:
        build_rel = pkg_build if isinstance(pkg_build, str) else "build.rs"
        build_path = _join_rel(crate_dir, build_rel)
        if build_path in rs_set:
            crate.targets.append(
                CrateTarget(
                    name=norm_pkg_name,
                    kind="build",
                    root_path=build_path,
                    edition=edition,
                    crate_dir=crate_dir,
                )
            )

    return crate


def _match_macro_invocation(tokens: list[Token], idx: int, end: int) -> tuple[int, int] | None:
    """If tokens[idx:] starts an item-level macro invocation `<path>! <delim>...`,
    return (open_delim_idx, close_delim_idx). Returns None otherwise."""
    i = idx
    if i >= end:
        return None
    leading_colon = False
    if tokens[i].text == "::":
        leading_colon = True
        i += 1
    if i >= end or tokens[i].kind != "IDENT":
        return None
    first = tokens[i].text
    if first == "macro_rules":
        return None
    if first in _ITEM_KEYWORDS and (
        leading_colon
        or first not in ("crate", "self", "super")
        or i + 1 >= end
        or tokens[i + 1].text != "::"
    ):
        return None
    i += 1
    while i + 1 < end and tokens[i].text == "::" and tokens[i + 1].kind == "IDENT":
        i += 2
    if i >= end or tokens[i].text != "!":
        return None
    open_idx = i + 1
    if open_idx >= end:
        return None
    open_ch = tokens[open_idx].text
    if open_ch == "{":
        close_ch = "}"
    elif open_ch == "(":
        close_ch = ")"
    elif open_ch == "[":
        close_ch = "]"
    else:
        return None
    close_idx = find_matching(tokens, open_idx, open_ch, close_ch, end)
    if close_idx is None:
        return None
    return (open_idx, close_idx)


@dataclass(frozen=True)
class _ExtModDecl:
    ident: str
    is_cfg_test: bool
    path_vals: tuple[str, ...]
    inline_stack: tuple[tuple[str, tuple[str, ...]], ...]


def _scan_mod_decls(
    tokens: list[Token],
    start: int,
    end: int,
    parent_test_scope: bool,
    inline_stack: tuple[tuple[str, tuple[str, ...]], ...],
    out: list[_ExtModDecl],
    macro_depth: int = 0,
) -> bool:
    """Scan a module token slice for external `mod foo;`, inline `mod foo { ... }`,
    and item-level macro wrappers. Returns True if an inner `#![cfg(test)]` was seen."""
    pending_attrs: list[tuple[int, int]] = []
    at_item_start = True
    has_inner_cfg_test = False
    i = start

    while i < end:
        tok = tokens[i]
        t = tok.text

        # Attributes: #[...] (outer) and #![...] (inner)
        if t == "#":
            res = parse_attr_span(tokens, i, end)
            if res is not None:
                next_i, is_inner = res
                if is_inner:
                    if attr_is_cfg_test(tokens, i, next_i):
                        parent_test_scope = True
                        has_inner_cfg_test = True
                elif at_item_start:
                    pending_attrs.append((i, next_i))
                i = next_i
                continue
            i += 1
            continue

        # Visibility modifier `pub` or `pub(...)` before an item
        if at_item_start and tok.kind == "IDENT" and t == "pub":
            i += 1
            if i < end and tokens[i].text == "(":
                close = find_matching(tokens, i, "(", ")", end)
                i = (close + 1) if close is not None else (i + 1)
            continue

        # `mod <ident>;` or `mod <ident> { ... }`
        if at_item_start and tok.kind == "IDENT" and t == "mod":
            attrs = pending_attrs
            pending_attrs = []
            if i + 1 < end and tokens[i + 1].kind == "IDENT":
                mod_ident = strip_raw(tokens[i + 1].text)
                k = i + 2
                mod_is_test = parent_test_scope or any(
                    attr_is_cfg_test(tokens, a_s, a_e) for a_s, a_e in attrs
                )
                path_vals = tuple(
                    p for a_s, a_e in attrs for p in attr_path_values(tokens, a_s, a_e)
                )
                if k < end and tokens[k].text == ";":
                    out.append(_ExtModDecl(mod_ident, mod_is_test, path_vals, inline_stack))
                    i = k + 1
                    at_item_start = True
                    continue
                if k < end and tokens[k].text == "{":
                    close = find_matching(tokens, k, "{", "}", end)
                    if close is not None:
                        _scan_mod_decls(
                            tokens,
                            k + 1,
                            close,
                            mod_is_test,
                            inline_stack + ((mod_ident, path_vals),),
                            out,
                            macro_depth,
                        )
                        i = close + 1
                        at_item_start = True
                        continue
            i += 1
            at_item_start = False
            continue

        # Skip `macro_rules! name { ... }` definitions (bodies are templates, not items)
        if (
            at_item_start
            and tok.kind == "IDENT"
            and t == "macro_rules"
            and i + 1 < end
            and tokens[i + 1].text == "!"
        ):
            pending_attrs = []
            j = i + 2
            if j < end and tokens[j].kind == "IDENT":
                j += 1
            if j < end and tokens[j].text in ("{", "(", "["):
                open_ch = tokens[j].text
                close_ch = "}" if open_ch == "{" else (")" if open_ch == "(" else "]")
                close = find_matching(tokens, j, open_ch, close_ch, end)
                i = (close + 1) if close is not None else (j + 1)
                if i < end and tokens[i].text == ";":
                    i += 1
                at_item_start = True
                continue
            i = j
            at_item_start = False
            continue

        # Item-level macro invocation `<path>! { ... }` / `<path>!(...)`
        if at_item_start and macro_depth < _MAX_MACRO_DEPTH:
            mac = _match_macro_invocation(tokens, i, end)
            if mac is not None:
                open_idx, close_idx = mac
                attrs = pending_attrs
                pending_attrs = []
                mac_is_test = parent_test_scope or any(
                    attr_is_cfg_test(tokens, a_s, a_e) for a_s, a_e in attrs
                )
                for s, e in iter_macro_body_slices(tokens, open_idx + 1, close_idx):
                    _scan_mod_decls(
                        tokens,
                        s,
                        e,
                        mac_is_test,
                        inline_stack,
                        out,
                        macro_depth + 1,
                    )
                i = close_idx + 1
                if i < end and tokens[i].text == ";":
                    i += 1
                at_item_start = True
                continue

        # Delimited groups and statement terminators
        if t in ("{", "(", "["):
            pending_attrs = []
            close_ch = "}" if t == "{" else (")" if t == "(" else "]")
            close = find_matching(tokens, i, t, close_ch, end)
            i = (close + 1) if close is not None else (i + 1)
            if t == "{":
                at_item_start = True
            else:
                at_item_start = False
            continue

        if t == ";":
            pending_attrs = []
            at_item_start = True
            i += 1
            continue

        pending_attrs = []
        at_item_start = False
        i += 1

    return has_inner_cfg_test


def _resolve_mod_files(
    current_file: str,
    is_crate_root: bool,
    decl: _ExtModDecl,
    rs_set: set[str],
) -> list[str]:
    """Resolve an external `mod` declaration to matching file paths in rs_set."""
    cur_dir = posixpath.dirname(current_file)
    cur_base = posixpath.basename(current_file)
    cur_stem = cur_base.removesuffix(".rs")

    if is_crate_root or cur_base == "mod.rs":
        base_dir = cur_dir
    else:
        base_dir = _join_rel(cur_dir, cur_stem)

    search_dirs: list[str] = [base_dir]
    for inl_ident, inl_paths in decl.inline_stack:
        next_dirs: list[str] = []
        seen_d: set[str] = set()
        if inl_paths:
            for p in inl_paths:
                for d in search_dirs:
                    cand = _join_rel(d, p)
                    if cand not in seen_d:
                        seen_d.add(cand)
                        next_dirs.append(cand)
                fallback = _join_rel(cur_dir, p)
                if fallback not in seen_d:
                    seen_d.add(fallback)
                    next_dirs.append(fallback)
        else:
            for d in search_dirs:
                cand = _join_rel(d, inl_ident)
                if cand not in seen_d:
                    seen_d.add(cand)
                    next_dirs.append(cand)
        search_dirs = next_dirs

    resolved: list[str] = []
    seen_res: set[str] = set()

    if decl.path_vals:
        for p in decl.path_vals:
            candidates: list[str] = []
            for sd in search_dirs:
                candidates.append(_join_rel(sd, p))
            candidates.append(_join_rel(cur_dir, p))
            for cand in candidates:
                if cand in rs_set and cand not in seen_res:
                    seen_res.add(cand)
                    resolved.append(cand)
                    break
        return resolved

    for sd in search_dirs:
        for cand in (
            _join_rel(sd, f"{decl.ident}.rs"),
            _join_rel(sd, f"{decl.ident}/mod.rs"),
        ):
            if cand in rs_set and cand not in seen_res:
                seen_res.add(cand)
                resolved.append(cand)
                break
        if resolved:
            break

    return resolved


def discover_workspace(
    repo: str,
    rs_files: list[str],
    texts: dict[str, str],
    warnings: list[str],
) -> WorkspaceGraph:
    """Discover Cargo crates, targets, dependencies, and the Rust module tree."""
    graph = WorkspaceGraph()
    rs_set = set(rs_files)
    direct_rs, subdir_mains = _index_rs_by_dir(rs_files)

    manifests, workspaces = _discover_manifests(repo, rs_files, warnings)

    # Parse crates
    for crate_dir in sorted(manifests):
        data = manifests[crate_dir]
        ws = _enclosing_workspace(crate_dir, workspaces)
        crate = _parse_crate(crate_dir, data, ws, rs_set, direct_rs, subdir_mains, warnings)
        if crate is None:
            continue
        graph.crates.append(crate)
        has_lib = False
        for tgt in crate.targets:
            if tgt.kind in ("lib", "proc-macro"):
                has_lib = True
                graph.workspace_crates.add(tgt.name)
        if has_lib:
            graph.workspace_crates.add(crate.name)
            graph.workspace_crates.add(_norm_ident(crate.package_name))

    # Walk module trees in priority order (lib -> proc-macro -> bin -> example -> bench -> build -> test)
    all_targets: list[tuple[CrateInfo, CrateTarget]] = [
        (crate, tgt) for crate in graph.crates for tgt in crate.targets
    ]
    all_targets.sort(
        key=lambda ct: (
            _TARGET_PRIORITY.get(ct[1].kind, 9),
            ct[0].root_dir,
            ct[1].root_path,
        )
    )

    for crate, tgt in all_targets:
        graph.crate_by_root.setdefault(tgt.root_path, crate)

    tok_cache: dict[str, list[Token]] = {}

    def _get_tokens(rel_path: str) -> list[Token]:
        cached = tok_cache.get(rel_path)
        if cached is not None:
            return cached
        src = texts.get(rel_path)
        if src is None:
            try:
                with open(os.path.join(repo, rel_path), encoding="utf-8", errors="replace") as fh:
                    src = fh.read()
            except OSError as exc:
                warnings.append(f"Failed to read {rel_path}: {exc}")
                src = ""
        toks = tokenize(src)
        tok_cache[rel_path] = toks
        return toks

    mod_children_seen: dict[str, set[tuple[str, str, bool]]] = {}

    def _record_child(parent_path: str, mod_ident: str, child_path: str, is_cfg_test: bool) -> None:
        seen = mod_children_seen.setdefault(parent_path, set())
        entry = (mod_ident, child_path, is_cfg_test)
        if entry not in seen:
            seen.add(entry)
            graph.mod_children.setdefault(parent_path, []).append(entry)

    def _register_module(
        path: str,
        tgt: CrateTarget,
        mod_path: tuple[str, ...],
        is_test_scope: bool,
        parent_path: str | None,
    ) -> None:
        existing = graph.modules.get(path)
        if existing is None:
            graph.modules[path] = ModuleNode(
                path=path,
                crate_name=tgt.name,
                mod_path=mod_path,
                target_kind=tgt.kind,
                is_test_scope=is_test_scope,
                parent_path=parent_path,
                crate_root=tgt.root_path,
            )
        elif existing.is_test_scope and not is_test_scope:
            existing.is_test_scope = False

    for _crate, tgt in all_targets:
        root_is_test = tgt.kind == "test"
        _register_module(tgt.root_path, tgt, (), root_is_test, None)

        # file_path -> visited_is_test_scope (at most one non-test walk per file per target)
        visited: dict[str, bool] = {
            tgt.root_path: root_is_test,
        }
        stack: list[tuple[str, tuple[str, ...], bool, bool, frozenset[str]]] = [
            (tgt.root_path, (), root_is_test, True, frozenset({tgt.root_path})),
        ]

        while stack:
            cur_path, cur_mod_path, cur_is_test, is_root, ancestors = stack.pop()
            toks = _get_tokens(cur_path)
            decls: list[_ExtModDecl] = []
            has_inner_cfg_test = _scan_mod_decls(toks, 0, len(toks), cur_is_test, (), decls)
            if has_inner_cfg_test and cur_path in graph.modules:
                graph.modules[cur_path].is_test_scope = True

            for decl in decls:
                child_files = _resolve_mod_files(cur_path, is_root, decl, rs_set)
                inl_names = tuple(name for name, _ in decl.inline_stack)
                child_mod_path = cur_mod_path + inl_names + (decl.ident,)
                parent_mod_key = f"{cur_path}::{'::'.join(inl_names)}" if inl_names else cur_path
                for child_path in child_files:
                    _record_child(parent_mod_key, decl.ident, child_path, decl.is_cfg_test)
                    _register_module(
                        child_path,
                        tgt,
                        child_mod_path,
                        decl.is_cfg_test,
                        cur_path,
                    )
                    if child_path in ancestors:
                        continue
                    prev_test = visited.get(child_path)
                    if prev_test is None or (prev_test and not decl.is_cfg_test):
                        visited[child_path] = decl.is_cfg_test
                        stack.append(
                            (
                                child_path,
                                child_mod_path,
                                decl.is_cfg_test,
                                False,
                                ancestors | {child_path},
                            )
                        )

    # Orphan fallback for any unreached .rs file
    default_crate = _norm_ident(os.path.basename(os.path.abspath(repo)) or "crate")
    crates_by_depth = sorted(graph.crates, key=lambda c: len(c.root_dir), reverse=True)

    for rs_path in rs_files:
        if rs_path in graph.modules:
            continue
        owner_name = default_crate
        rel_from_crate = rs_path
        for c in crates_by_depth:
            if not c.root_dir:
                owner_name = c.name
                rel_from_crate = rs_path
                break
            prefix = c.root_dir + "/"
            if rs_path.startswith(prefix):
                owner_name = c.name
                rel_from_crate = rs_path[len(prefix) :]
                break

        rel_from_crate = rel_from_crate.removeprefix("src/")
        parts = [p for p in rel_from_crate.split("/") if p]
        if parts:
            last = parts[-1]
            if last in ("mod.rs", "lib.rs", "main.rs"):
                parts = parts[:-1]
            elif last.endswith(".rs"):
                parts[-1] = last[:-3]
        mod_path = tuple(_norm_ident(p) for p in parts)

        graph.modules[rs_path] = ModuleNode(
            path=rs_path,
            crate_name=owner_name,
            mod_path=mod_path,
            target_kind="orphan",
            is_test_scope=False,
            parent_path=None,
            crate_root=rs_path,
        )

    return graph
