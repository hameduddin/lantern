"""Pure-stdlib Swift indexer backend for Lantern.

Parses Swift source files (.swift) with a Swift lexer (handling nested /* /* ... */ */ block
comments, // and /// doc comments, multiline \"\"\"...\"\"\" and raw extended #\"...\"# strings with
\\(...) interpolation, backtick-escaped identifiers, @Attributes, and #directives), discovers
SwiftPM targets from Package.swift manifests, extracts classes, structs, enums, actors, protocols,
typealiases, macros, extensions (attaching members and conformances to resolved types), functions,
methods, initializers, deinitializers, subscripts, properties, and enum cases, resolves cross-file
and cross-module references, emits visibility / entry_point / test_case / test_scope / external_use
facts, and extracts control-flow statements for the Lantern CFG viewer.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass

from lantern.model import FactRec, IndexData, OccRec, RelRec, SymbolRec

SOURCE_NAME = "swift-stdlib"

SWIFT_KEYWORDS = frozenset({
    "associatedtype", "as", "break", "case", "catch", "class", "continue",
    "default", "defer", "deinit", "do", "else", "enum", "extension",
    "fallthrough", "false", "fileprivate", "for", "func", "guard", "if",
    "import", "in", "init", "inout", "internal", "is", "let", "nil",
    "operator", "private", "protocol", "public", "repeat", "rethrows",
    "return", "self", "Self", "static", "struct", "subscript", "super",
    "switch", "throw", "throws", "true", "try", "typealias", "var",
    "where", "while",
})

SWIFT_ACCESS_MODIFIERS = frozenset({
    "open", "public", "package", "internal", "fileprivate", "private",
})

SWIFT_DECL_MODIFIERS = frozenset({
    "open", "public", "package", "internal", "fileprivate", "private",
    "final", "static", "override", "mutating", "nonmutating", "convenience",
    "required", "lazy", "weak", "unowned", "indirect", "optional", "dynamic",
    "infix", "prefix", "postfix", "nonisolated", "isolated", "distributed",
    "consuming", "borrowing", "async",
})

SWIFT_BUILTINS = frozenset({
    "Any", "AnyObject", "AnyClass", "Bool", "Character", "Double", "Float",
    "Float16", "Float32", "Float64", "Int", "Int8", "Int16", "Int32", "Int64",
    "UInt", "UInt8", "UInt16", "UInt32", "UInt64", "String", "Substring",
    "StaticString", "Void", "Never", "Optional", "Array", "Dictionary", "Set",
    "Result", "Error", "Sendable", "Equatable", "Hashable", "Comparable",
    "Codable", "Encodable", "Decodable", "Identifiable", "CustomStringConvertible",
    "Sequence", "Collection", "IteratorProtocol", "AsyncSequence", "Task",
    "UnsafePointer", "UnsafeMutablePointer", "UnsafeRawPointer",
    "UnsafeBufferPointer", "Data", "Date", "URL", "UUID", "TimeInterval",
    "print", "debugPrint", "dump", "fatalError", "precondition",
    "preconditionFailure", "assert", "assertionFailure", "min", "max", "abs",
    "zip", "stride", "swap", "type", "withUnsafePointer", "withCheckedContinuation",
    "withCheckedThrowingContinuation", "withTaskGroup", "withThrowingTaskGroup",
    "true", "false", "nil", "self", "Self", "super", "some", "any",
})

_NON_ANGLE_OPS = frozenset({
    ";", "{", "}", "==", "!=", "===", "!==", "<=", ">=", "&&", "||", "=",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "+", "-", "*", "/", "%",
    "^", "|", "!", "++", "--", "??", "...", "..<",
})

_CONT_OPS = frozenset({
    "+", "-", "*", "/", "%", "&", "|", "^", "&&", "||", "==", "!=", "===",
    "!==", "<", "<=", ">", ">=", "=", ",", "??", "?", ":", "->", "+",
})

_IMPORT_KINDS = frozenset({
    "typealias", "struct", "class", "enum", "protocol", "let", "var", "func",
})

_ENTRY_ATTRS = frozenset({"main", "UIApplicationMain", "NSApplicationMain"})

_SKIP_DIRS = frozenset({
    ".git", ".lantern", ".build", "Pods", "DerivedData", "node_modules",
})


@dataclass(frozen=True)
class Tok:
    kind: str   # IDENT, KW, STR, NUM, OP, COMMENT, ATTR, HASH
    val: str
    line: int
    col: int
    end_line: int
    end_col: int


def _advance_pos(chunk: str, line: int, col: int) -> tuple[int, int]:
    nl = chunk.count("\n")
    if nl:
        return line + nl, len(chunk.rsplit("\n", 1)[1]) + 1
    return line, col + len(chunk)


def _skip_block_comment_idx(text: str, i: int, n: int) -> int:
    """Starting at `/*` (`text[i:i+2] == '/*'`), return index right after matching `*/` (nested)."""
    j = i + 2
    depth = 1
    while j < n and depth > 0:
        if text[j] == "/" and j + 1 < n and text[j + 1] == "*":
            depth += 1
            j += 2
            continue
        if text[j] == "*" and j + 1 < n and text[j + 1] == "/":
            depth -= 1
            j += 2
            continue
        j += 1
    return j


def _skip_swift_string_idx(text: str, i: int, n: int) -> int:
    """Starting at optional `#*` followed by `"` or `\"\"\"`, return index right after the string."""
    j = i
    hashes = 0
    while j < n and text[j] == "#":
        hashes += 1
        j += 1
    if j >= n or text[j] != '"':
        return i + 1

    multiline = text[j:j + 3] == '"""'
    j += 3 if multiline else 1
    close_delim = ('"""' if multiline else '"') + ("#" * hashes)
    close_len = len(close_delim)
    esc_prefix = "\\" + ("#" * hashes)
    esc_len = len(esc_prefix)

    while j < n:
        if not multiline and text[j] == "\n":
            return j
        if text[j:j + esc_len] == esc_prefix:
            nxt = j + esc_len
            if nxt < n and text[nxt] == "(":
                # String interpolation \(...) or \#(...)
                j = _skip_interpolation_idx(text, nxt, n)
                continue
            # Regular escape sequence
            j = min(n, nxt + 1)
            continue
        if text[j:j + close_len] == close_delim:
            return j + close_len
        j += 1
    return n


def _skip_interpolation_idx(text: str, open_paren: int, n: int) -> int:
    """Starting at `(` of `\\(...)`, return index right after matching `)`."""
    j = open_paren + 1
    depth = 1
    while j < n and depth > 0:
        ch = text[j]
        if ch == "(":
            depth += 1
            j += 1
        elif ch == ")":
            depth -= 1
            j += 1
        elif ch == "/" and j + 1 < n and text[j + 1] == "/":
            nl = text.find("\n", j)
            j = n if nl == -1 else nl + 1
        elif ch == "/" and j + 1 < n and text[j + 1] == "*":
            j = _skip_block_comment_idx(text, j, n)
        elif ch == '"':
            j = _skip_swift_string_idx(text, j, n)
        elif ch == "#":
            k = j
            while k < n and text[k] == "#":
                k += 1
            if k < n and text[k] == '"':
                j = _skip_swift_string_idx(text, j, n)
            else:
                j += 1
        else:
            j += 1
    return j


def tokenize_swift(text: str) -> list[Tok]:
    """Lex Swift source text into 1-based line/col tokens (retaining comments for doc attachment)."""
    toks: list[Tok] = []
    n = len(text)
    i = 0
    line = 1
    col = 1

    while i < n:
        ch = text[i]
        if ch == "\n":
            i += 1
            line += 1
            col = 1
            continue
        if ch in " \t\r\f\v":
            i += 1
            col += 1
            continue

        # Line comment // or ///
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            start_l, start_c = line, col
            j = text.find("\n", i)
            if j == -1:
                j = n
            val = text[i:j]
            toks.append(Tok("COMMENT", val, start_l, start_c, start_l, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Nested block comment /* ... */ or /** ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            start_l, start_c = line, col
            j = _skip_block_comment_idx(text, i, n)
            val = text[i:j]
            end_l, end_c = _advance_pos(val, line, col)
            toks.append(Tok("COMMENT", val, start_l, start_c, end_l, end_c))
            line, col = end_l, end_c
            i = j
            continue

        # Regular or multiline string literal ("..." or """...""")
        if ch == '"':
            start_l, start_c = line, col
            j = _skip_swift_string_idx(text, i, n)
            val = text[i:j]
            end_l, end_c = _advance_pos(val, line, col)
            toks.append(Tok("STR", val, start_l, start_c, end_l, end_c))
            line, col = end_l, end_c
            i = j
            continue

        # Raw extended delimiter string (#"..."#, ##"..."##, #"""..."""#) or #directive
        if ch == "#":
            k = i
            while k < n and text[k] == "#":
                k += 1
            if k < n and text[k] == '"':
                start_l, start_c = line, col
                j = _skip_swift_string_idx(text, i, n)
                val = text[i:j]
                end_l, end_c = _advance_pos(val, line, col)
                toks.append(Tok("STR", val, start_l, start_c, end_l, end_c))
                line, col = end_l, end_c
                i = j
                continue
            if k == i + 1 and k < n and (text[k].isalpha() or text[k] == "_"):
                start_c = col
                j = k + 1
                while j < n and (text[j].isalnum() or text[j] == "_"):
                    j += 1
                val = text[i:j]
                toks.append(Tok("HASH", val, line, start_c, line, start_c + len(val)))
                col += j - i
                i = j
                continue
            toks.append(Tok("OP", "#", line, col, line, col + 1))
            col += 1
            i += 1
            continue

        # @Attribute
        if ch == "@" and i + 1 < n and (text[i + 1].isalpha() or text[i + 1] == "_"):
            start_c = col
            j = i + 2
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            val = text[i:j]
            toks.append(Tok("ATTR", val, line, start_c, line, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Backtick-escaped identifier `default`
        if ch == "`":
            end_bt = text.find("`", i + 1)
            nl_pos = text.find("\n", i + 1)
            if end_bt != -1 and (nl_pos == -1 or end_bt < nl_pos):
                inner = text[i + 1:end_bt]
                tok_len = end_bt - i + 1
                if inner:
                    toks.append(Tok("IDENT", inner, line, col + 1, line, col + 1 + len(inner)))
                col += tok_len
                i = end_bt + 1
                continue
            toks.append(Tok("OP", "`", line, col, line, col + 1))
            col += 1
            i += 1
            continue

        # Identifier / Keyword
        if ch.isalpha() or ch == "_":
            start_c = col
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            val = text[i:j]
            kind = "KW" if val in SWIFT_KEYWORDS else "IDENT"
            toks.append(Tok(kind, val, line, start_c, line, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Number literal (avoid swallowing `...` / `..<` / `.member` after integer)
        if ch.isdigit():
            start_c = col
            prefix = text[i:i + 2]
            is_hex = prefix in ("0x", "0X")
            is_bin_oct = prefix in ("0b", "0B", "0o", "0O")
            j = i + (2 if (is_hex or is_bin_oct) else 1)
            seen_dot = False
            while j < n:
                c2 = text[j]
                if c2.isalnum() or c2 == "_":
                    if (
                        ((not is_hex and not is_bin_oct and c2 in ("e", "E")) or (is_hex and c2 in ("p", "P")))
                        and j + 2 < n
                        and text[j + 1] in ("+", "-")
                        and text[j + 2].isdigit()
                    ):
                        j += 2
                        continue
                    j += 1
                    continue
                if c2 == "." and not seen_dot and not is_bin_oct and j + 1 < n and text[j + 1].isdigit():
                    seen_dot = True
                    j += 1
                    continue
                break
            val = text[i:j]
            toks.append(Tok("NUM", val, line, start_c, line, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Operators (keep `<` and `>` as single tokens for nested generics)
        start_c = col
        tri = text[i:i + 3]
        duo = text[i:i + 2]
        if tri in ("...", "..<", "===", "!=="):
            val = tri
        elif duo in (
            "->", "==", "!=", "<=", ">=", "&&", "||", "??",
            "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
        ):
            val = duo
        else:
            val = ch
        toks.append(Tok("OP", val, line, start_c, line, start_c + len(val)))
        col += len(val)
        i += len(val)

    return toks


def _find_matching(code: list[Tok], idx: int, open_ch: str, close_ch: str, limit: int | None = None) -> int:
    """Return index of matching closing delimiter for `code[idx]`, or `hi - 1`."""
    hi = len(code) if limit is None else min(limit, len(code))
    depth = 0
    j = idx
    while j < hi:
        if code[j].kind == "OP":
            if code[j].val == open_ch:
                depth += 1
            elif code[j].val == close_ch:
                depth -= 1
                if depth == 0:
                    return j
        j += 1
    return max(idx, hi - 1)


def _find_matching_angle(code: list[Tok], idx: int, limit: int | None = None) -> int | None:
    """Match `< ... >` for Swift generics; return closing index or None if not a balanced generic."""
    hi = len(code) if limit is None else min(limit, len(code))
    if idx >= hi or code[idx].kind != "OP" or code[idx].val != "<":
        return None
    depth = 0
    j = idx
    while j < hi:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val == "<":
                depth += 1
            elif tk.val == ">":
                depth -= 1
                if depth == 0:
                    return j
            elif tk.val in _NON_ANGLE_OPS:
                return None
            elif tk.val == "(":
                j = _find_matching(code, j, "(", ")", hi)
            elif tk.val == "[":
                j = _find_matching(code, j, "[", "]", hi)
        elif tk.kind == "KW" and tk.val in (
            "func", "class", "struct", "enum", "protocol", "extension",
            "return", "if", "guard", "for", "while", "switch", "do",
        ):
            return None
        j += 1
    return None


def _doc_before(comments_by_end: dict[int, list[Tok]], start_line: int) -> str | None:
    """Collect contiguous ///, /** */, //, or /* */ comments ending directly above start_line."""
    lines_out: list[str] = []
    cur = start_line - 1
    while cur >= 1 and cur in comments_by_end:
        chunk = comments_by_end[cur]
        for t in reversed(chunk):
            raw = t.val
            if raw.startswith("///"):
                lines_out.append(raw[3:].strip())
            elif raw.startswith("//"):
                lines_out.append(raw[2:].strip())
            elif raw.startswith("/*") and raw.endswith("*/"):
                body = raw[3:-2] if raw.startswith("/**") else raw[2:-2]
                inner = [ln.strip().lstrip("*").strip() for ln in body.splitlines()]
                lines_out.extend(reversed([x for x in inner if x]))
            cur = t.line - 1
    if not lines_out:
        return None
    lines_out.reverse()
    return "\n".join(lines_out).strip() or None


def _sig_text(lines: list[str], start_line: int, end_line: int, stop_before_brace: bool = True) -> str:
    chunk = "\n".join(lines[max(0, start_line - 1):min(len(lines), end_line)])
    if stop_before_brace:
        chunk = re.sub(r"\s*\{\s*$", "", chunk)
    return " ".join(chunk.split()).strip()[:240]


def _unquote_swift_str(raw: str) -> str:
    s = raw.strip("#")
    if s.startswith('"""') and s.endswith('"""') and len(s) >= 6:
        return s[3:-3].strip()
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        return s[1:-1]
    return s


# ---------------------------------------------------------------------------
# Package.swift Manifest Discovery
# ---------------------------------------------------------------------------

@dataclass
class _TargetSpec:
    dir_rel: str
    name: str
    kind: str  # library, executable, test, macro
    deps: list[str]


def _parse_package_swift_file(pkg_rel_dir: str, text: str) -> list[_TargetSpec]:
    """Extract target specs (name, path, kind, dependencies) from a Package.swift manifest."""
    code = [t for t in tokenize_swift(text) if t.kind != "COMMENT"]
    n = len(code)
    targets: list[_TargetSpec] = []
    target_calls = {
        "target": "library",
        "executableTarget": "executable",
        "testTarget": "test",
        "macro": "macro",
    }

    i = 0
    while i < n:
        tk = code[i]
        if (
            tk.kind == "OP"
            and tk.val == "."
            and i + 2 < n
            and code[i + 1].kind == "IDENT"
            and code[i + 1].val in target_calls
            and code[i + 2].kind == "OP"
            and code[i + 2].val == "("
        ):
            tkind = target_calls[code[i + 1].val]
            end_p = _find_matching(code, i + 2, "(", ")", n)
            name = ""
            custom_path = ""
            deps: list[str] = []

            # Parse top-level labeled args inside target(...)
            j = i + 3
            while j < end_p:
                if (
                    code[j].kind == "IDENT"
                    and j + 2 < end_p
                    and code[j + 1].kind == "OP"
                    and code[j + 1].val == ":"
                ):
                    label = code[j].val
                    val_idx = j + 2
                    if label == "name" and code[val_idx].kind == "STR":
                        name = _unquote_swift_str(code[val_idx].val)
                        j = val_idx + 1
                        continue
                    if label == "path" and code[val_idx].kind == "STR":
                        custom_path = _unquote_swift_str(code[val_idx].val).strip("/")
                        j = val_idx + 1
                        continue
                    if label == "dependencies" and code[val_idx].kind == "OP" and code[val_idx].val == "[":
                        end_b = _find_matching(code, val_idx, "[", "]", end_p)
                        k = val_idx + 1
                        while k < end_b:
                            if code[k].kind == "STR":
                                deps.append(_unquote_swift_str(code[k].val))
                                k += 1
                                continue
                            if (
                                code[k].kind == "OP"
                                and code[k].val == "."
                                and k + 2 < end_b
                                and code[k + 1].kind == "IDENT"
                                and code[k + 1].val in ("target", "product", "byName")
                                and code[k + 2].kind == "OP"
                                and code[k + 2].val == "("
                            ):
                                end_dp = _find_matching(code, k + 2, "(", ")", end_b)
                                m = k + 3
                                while m < end_dp:
                                    if (
                                        code[m].kind == "IDENT"
                                        and code[m].val == "name"
                                        and m + 2 < end_dp
                                        and code[m + 1].kind == "OP"
                                        and code[m + 1].val == ":"
                                        and code[m + 2].kind == "STR"
                                    ):
                                        deps.append(_unquote_swift_str(code[m + 2].val))
                                        break
                                    m += 1
                                k = end_dp + 1
                                continue
                            k += 1
                        j = end_b + 1
                        continue
                if code[j].kind == "OP" and code[j].val in ("(", "[", "{"):
                    close = {"(": ")", "[": "]", "{": "}"}[code[j].val]
                    j = _find_matching(code, j, code[j].val, close, end_p) + 1
                    continue
                j += 1

            if name:
                if custom_path:
                    tdir = custom_path
                elif tkind == "test":
                    tdir = f"Tests/{name}"
                else:
                    tdir = f"Sources/{name}"
                full_rel = f"{pkg_rel_dir}/{tdir}".strip("/") if pkg_rel_dir else tdir
                targets.append(_TargetSpec(dir_rel=full_rel, name=name, kind=tkind, deps=deps))
            i = end_p + 1
            continue
        i += 1

    return targets


def _discover_swift_targets(repo: str) -> list[_TargetSpec]:
    """Walk `repo` for `Package.swift` manifests and return targets sorted longest-dir first."""
    targets: list[_TargetSpec] = []
    for cur, dirs, filenames in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        if "Package.swift" not in filenames:
            continue
        rel_dir = os.path.relpath(cur, repo).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        try:
            with open(os.path.join(cur, "Package.swift"), encoding="utf-8", errors="replace") as f:
                text = f.read()
            targets.extend(_parse_package_swift_file(rel_dir, text))
        except OSError:
            pass
    targets.sort(key=lambda t: len(t.dir_rel), reverse=True)
    return targets


def _infer_module_for_file(path: str, repo: str, targets: list[_TargetSpec]) -> tuple[str, bool]:
    """Return `(module_name, is_test_target)` for relative path `path`."""
    norm = path.replace(os.sep, "/")
    for t in targets:
        if t.dir_rel and (norm.startswith(t.dir_rel + "/") or norm == t.dir_rel):
            return t.name, (t.kind == "test")

    parts = norm.split("/")
    for marker, is_test in (("Sources", False), ("Tests", True)):
        if marker in parts:
            idx = parts.index(marker)
            if idx + 1 < len(parts) - 1:
                return parts[idx + 1], is_test

    is_test_path = (
        norm.startswith("Tests/")
        or "/Tests/" in norm
        or os.path.basename(norm).endswith(("Tests.swift", "Test.swift"))
    )
    if len(parts) > 1:
        return parts[0], is_test_path
    repo_name = os.path.basename(os.path.abspath(repo)) or "Main"
    return repo_name, is_test_path


# ---------------------------------------------------------------------------
# Parsing Helpers
# ---------------------------------------------------------------------------

def _read_qualified_name(code: list[Tok], idx: int, limit: int) -> tuple[str, int, Tok | None]:
    """Read `A.B.C` starting at `idx`. Returns `(dotted_name, next_idx, last_tok)`."""
    parts: list[str] = []
    last_tok: Tok | None = None
    j = idx
    while j < limit and code[j].kind == "IDENT":
        parts.append(code[j].val)
        last_tok = code[j]
        j += 1
        if j + 1 < limit and code[j].kind == "OP" and code[j].val == "." and code[j + 1].kind == "IDENT":
            j += 1
            continue
        break
    return ".".join(parts), j, last_tok


def _skip_hash_directive_line(code: list[Tok], idx: int, limit: int) -> int:
    """Skip a `#if ...`, `#elseif ...`, `#else`, `#endif`, `#sourceLocation(...)` directive line."""
    line = code[idx].line
    j = idx + 1
    while j < limit and code[j].line == line:
        if code[j].kind == "OP" and code[j].val == "(":
            j = _find_matching(code, j, "(", ")", limit) + 1
            continue
        j += 1
    return j


def _skip_attrs_and_mods(
    code: list[Tok],
    idx: int,
    limit: int,
) -> tuple[int, list[str], list[tuple[str, int, int, str | None]], int]:
    """Advance past `@Attributes(...)` and Swift declaration modifiers.

    Returns `(next_idx, modifiers, attrs, first_line)` where each item in `attrs` is
    `(attr_name, line, col, first_string_arg_or_None)`.
    """
    mods: list[str] = []
    attrs: list[tuple[str, int, int, str | None]] = []
    first_line = code[idx].line if idx < limit else 1
    j = idx
    while j < limit:
        tk = code[j]
        if tk.kind == "ATTR":
            aname = tk.val[1:]
            aline, acol = tk.line, tk.col + 1
            j += 1
            # Qualified attribute like @Module.Wrapper
            while j + 1 < limit and code[j].kind == "OP" and code[j].val == "." and code[j + 1].kind == "IDENT":
                aname = aname + "." + code[j + 1].val
                aline, acol = code[j + 1].line, code[j + 1].col
                j += 2
            str_arg: str | None = None
            if j < limit and code[j].kind == "OP" and code[j].val == "(":
                end_p = _find_matching(code, j, "(", ")", limit)
                if j + 1 < end_p and code[j + 1].kind == "STR":
                    str_arg = _unquote_swift_str(code[j + 1].val)
                j = end_p + 1
            attrs.append((aname, aline, acol, str_arg))
            continue

        # `private(set)`, `internal(set)`, `unowned(safe)`, etc.
        if (tk.kind in ("KW", "IDENT")) and tk.val in SWIFT_DECL_MODIFIERS:
            mod_val = tk.val
            if (
                j + 3 < limit
                and code[j + 1].kind == "OP"
                and code[j + 1].val == "("
                and code[j + 2].kind == "IDENT"
                and code[j + 3].kind == "OP"
                and code[j + 3].val == ")"
            ):
                mods.append(f"{mod_val}({code[j + 2].val})")
                j += 4
                continue
            mods.append(mod_val)
            j += 1
            continue

        # `class` as a modifier (`class func`, `class var`, `class let`, `class subscript`, `class override ...`)
        if tk.kind == "KW" and tk.val == "class" and j + 1 < limit:
            nxt = code[j + 1]
            if (nxt.kind == "KW" and nxt.val in ("func", "var", "let", "subscript")) or (
                nxt.kind in ("KW", "IDENT") and nxt.val in SWIFT_DECL_MODIFIERS
            ):
                mods.append("class")
                j += 1
                continue
        break
    return j, mods, attrs, first_line


def _visibility_from_mods(mods: list[str], default_vis: str = "internal") -> str:
    """Map Swift access modifiers to Lantern visibility: public / private / internal."""
    primary_acc: str | None = None
    for m in mods:
        if "(" in m:
            # e.g. private(set) only constrains the setter, not the getter
            continue
        if m in SWIFT_ACCESS_MODIFIERS:
            primary_acc = m
    if primary_acc in ("public", "open"):
        return "public"
    if primary_acc in ("private", "fileprivate"):
        return "private"
    if primary_acc in ("internal", "package"):
        return "internal"
    return default_vis


def _skip_swift_type(code: list[Tok], idx: int, limit: int) -> int:
    """Advance past a Swift type expression (generics, optionals, arrays, dicts, tuples, closures, compositions)."""
    j = idx
    while j < limit:
        tk = code[j]
        # Leading type attributes / keywords
        if tk.kind == "ATTR":
            j += 1
            if j < limit and code[j].kind == "OP" and code[j].val == "(":
                j = _find_matching(code, j, "(", ")", limit) + 1
            continue
        if (tk.kind == "IDENT" and tk.val in ("some", "any", "borrowing", "consuming", "isolated", "sending", "each", "repeat")) or (
            tk.kind == "KW" and tk.val == "inout"
        ):
            j += 1
            continue

        # Core type atom
        if tk.kind == "OP" and tk.val == "[":
            j = _find_matching(code, j, "[", "]", limit) + 1
        elif tk.kind == "OP" and tk.val == "(":
            j = _find_matching(code, j, "(", ")", limit) + 1
        elif tk.kind == "IDENT" or (tk.kind == "KW" and tk.val == "Self"):
            j += 1
            while j < limit:
                if code[j].kind == "OP" and code[j].val == "<":
                    end_a = _find_matching_angle(code, j, limit)
                    if end_a is not None:
                        j = end_a + 1
                        continue
                    break
                if code[j].kind == "OP" and code[j].val == "." and j + 1 < limit and (
                    code[j + 1].kind == "IDENT" or (code[j + 1].kind == "KW" and code[j + 1].val in ("Type", "Protocol", "Self"))
                ):
                    j += 2
                    continue
                break
        else:
            break

        # Postfix optional/IUO/variadic
        while j < limit and code[j].kind == "OP" and code[j].val in ("?", "!", "..."):
            j += 1

        # Function type `(A) async throws -> B` or protocol composition `A & B`
        save = j
        while j < limit and (
            (code[j].kind == "IDENT" and code[j].val == "async")
            or (code[j].kind == "KW" and code[j].val in ("throws", "rethrows"))
        ):
            j += 1
            if j < limit and code[j].kind == "OP" and code[j].val == "(":
                j = _find_matching(code, j, "(", ")", limit) + 1
        if j < limit and code[j].kind == "OP" and code[j].val == "->":
            j += 1
            continue
        j = save

        if j < limit and code[j].kind == "OP" and code[j].val == "&":
            j += 1
            continue
        break
    return j


def _extract_primary_type_name(code: list[Tok], lo: int, hi: int) -> str:
    """Extract the primary type name from a Swift type slice (unwrapping `some`/`any`/`inout`/`Optional`)."""
    j = lo
    while j < hi:
        tk = code[j]
        if tk.kind == "ATTR":
            j += 1
            if j < hi and code[j].kind == "OP" and code[j].val == "(":
                j = _find_matching(code, j, "(", ")", hi) + 1
            continue
        if (tk.kind == "IDENT" and tk.val in ("some", "any", "borrowing", "consuming", "isolated", "sending")) or (
            tk.kind == "KW" and tk.val == "inout"
        ):
            j += 1
            continue
        if tk.kind == "IDENT":
            qname, after, _ = _read_qualified_name(code, j, hi)
            if qname == "Optional" and after < hi and code[after].kind == "OP" and code[after].val == "<":
                end_a = _find_matching_angle(code, after, hi)
                if end_a is not None:
                    return _extract_primary_type_name(code, after + 1, end_a)
            return qname
        break
    return ""


def _parse_generic_param_names(code: list[Tok], lt_idx: int, gt_idx: int) -> set[str]:
    """Extract generic parameter names from `<T: Proto, U>`."""
    names: set[str] = set()
    j = lt_idx + 1
    expect_name = True
    depth = 0
    while j < gt_idx:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val in ("<", "(", "["):
                depth += 1
            elif tk.val in (">", ")", "]"):
                depth = max(0, depth - 1)
            elif tk.val == "," and depth == 0:
                expect_name = True
            elif tk.val == ":" and depth == 0:
                expect_name = False
        elif expect_name and tk.kind == "IDENT" and depth == 0:
            if tk.val not in ("each", "repeat"):
                names.add(tk.val)
                expect_name = False
        j += 1
    return names


def _parse_inheritance_list(code: list[Tok], idx: int, limit: int) -> tuple[list[tuple[str, int, int]], int]:
    """Parse `: SuperClass, Proto1<T>, Mod.Proto2` stopping before `where` or `{`."""
    supers: list[tuple[str, int, int]] = []
    j = idx
    while j < limit:
        tk = code[j]
        if (tk.kind == "OP" and tk.val in ("{", ";")) or (tk.kind == "KW" and tk.val == "where"):
            break
        if tk.kind == "OP" and tk.val == ",":
            j += 1
            continue
        if tk.kind == "OP" and tk.val == "~":
            # Swift noncopyable `~Copyable`
            j += 1
            if j < limit and code[j].kind == "IDENT":
                j += 1
            continue
        if tk.kind == "ATTR":
            j += 1
            if j < limit and code[j].kind == "OP" and code[j].val == "(":
                j = _find_matching(code, j, "(", ")", limit) + 1
            continue
        if tk.kind == "IDENT":
            if tk.val in ("some", "any"):
                j += 1
                continue
            qname, j2, last_tok = _read_qualified_name(code, j, limit)
            if qname and last_tok is not None and qname not in ("AnyObject", "Any"):
                supers.append((qname, last_tok.line, last_tok.col))
            j = j2
            if j < limit and code[j].kind == "OP" and code[j].val == "<":
                end_a = _find_matching_angle(code, j, limit)
                if end_a is not None:
                    j = end_a + 1
            continue
        if tk.kind == "KW" and tk.val == "class":
            # Legacy `protocol Foo: class`
            j += 1
            continue
        j += 1
    return supers, j


def _parse_swift_params(code: list[Tok], lo: int, hi: int) -> list[tuple[str, str]]:
    """Parse Swift parameter list `(_ x: Int, label name: MyType = def)` -> `[(param_name, type_name)]`."""
    params: list[tuple[str, str]] = []
    if lo >= hi:
        return params
    chunks: list[tuple[int, int]] = []
    seg_start = lo
    p_d = b_d = a_d = c_d = 0
    j = lo
    while j < hi:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val == "(":
                p_d += 1
            elif tk.val == ")":
                p_d = max(0, p_d - 1)
            elif tk.val == "[":
                b_d += 1
            elif tk.val == "]":
                b_d = max(0, b_d - 1)
            elif tk.val == "{":
                c_d += 1
            elif tk.val == "}":
                c_d = max(0, c_d - 1)
            elif tk.val == "<":
                a_d += 1
            elif tk.val == ">":
                a_d = max(0, a_d - 1)
            elif tk.val == "," and p_d == 0 and b_d == 0 and a_d == 0 and c_d == 0:
                chunks.append((seg_start, j))
                seg_start = j + 1
        j += 1
    chunks.append((seg_start, hi))

    for c_lo, c_hi in chunks:
        if c_lo >= c_hi:
            continue
        # Find top-level `:` separating param name(s) from type
        colon = None
        for k in range(c_lo, c_hi):
            if code[k].kind == "OP" and code[k].val == ":":
                colon = k
                break
        if colon is None:
            continue
        # Internal param name is the last IDENT before `:`
        pname = ""
        for k in range(colon - 1, c_lo - 1, -1):
            if code[k].kind == "IDENT":
                pname = code[k].val
                break
        # Find optional `=` default value at top level
        eq = c_hi
        pd = bd = ad = cd = 0
        for k in range(colon + 1, c_hi):
            v = code[k].val if code[k].kind == "OP" else ""
            if v == "(":
                pd += 1
            elif v == ")":
                pd = max(0, pd - 1)
            elif v == "[":
                bd += 1
            elif v == "]":
                bd = max(0, bd - 1)
            elif v == "{":
                cd += 1
            elif v == "}":
                cd = max(0, cd - 1)
            elif v == "<":
                ad += 1
            elif v == ">":
                ad = max(0, ad - 1)
            elif v == "=" and pd == 0 and bd == 0 and ad == 0 and cd == 0:
                eq = k
                break
        tname = _extract_primary_type_name(code, colon + 1, eq)
        if pname and pname != "_":
            params.append((pname, tname))
        else:
            params.append(("", tname))
    return params


def _count_call_args(code: list[Tok], open_paren: int, limit: int) -> int:
    """Count top-level comma-separated arguments in `(...)`."""
    end_p = _find_matching(code, open_paren, "(", ")", limit)
    if end_p <= open_paren + 1:
        return 0
    count = 1
    p_d = b_d = c_d = 0
    j = open_paren + 1
    while j < end_p:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val == "(":
                p_d += 1
            elif tk.val == ")":
                p_d = max(0, p_d - 1)
            elif tk.val == "[":
                b_d += 1
            elif tk.val == "]":
                b_d = max(0, b_d - 1)
            elif tk.val == "{":
                c_d += 1
            elif tk.val == "}":
                c_d = max(0, c_d - 1)
            elif tk.val == "," and p_d == 0 and b_d == 0 and c_d == 0:
                count += 1
        j += 1
    return count


def _skip_where_clause(code: list[Tok], idx: int, limit: int) -> int:
    """Starting at `KW('where')`, advance to `{`, `;`, or the next declaration/line boundary."""
    j = idx + 1
    cur_line = code[idx].line
    while j < limit:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val in ("{", ";"):
                break
            if tk.val == "(":
                j = _find_matching(code, j, "(", ")", limit) + 1
                cur_line = code[min(j - 1, limit - 1)].end_line
                continue
            if tk.val == "[":
                j = _find_matching(code, j, "[", "]", limit) + 1
                cur_line = code[min(j - 1, limit - 1)].end_line
                continue
            if tk.val == "<":
                end_a = _find_matching_angle(code, j, limit)
                if end_a is not None:
                    j = end_a + 1
                    cur_line = code[min(j - 1, limit - 1)].end_line
                    continue
        if tk.line > cur_line:
            prev = code[j - 1]
            # Stop on a new line if the previous token wasn't a continuation token and this starts a decl
            if not (prev.kind == "OP" and prev.val in (",", ":", "==", "&")):
                if tk.kind in ("ATTR", "HASH") or (
                    tk.kind == "KW" and tk.val in (
                        "func", "init", "deinit", "var", "let", "subscript", "class",
                        "struct", "enum", "protocol", "extension", "typealias",
                        "associatedtype", "case", "public", "private", "fileprivate",
                        "internal", "static",
                    )
                ) or (tk.kind == "IDENT" and tk.val in SWIFT_DECL_MODIFIERS):
                    break
        cur_line = tk.end_line
        j += 1
    return j


def _parse_block_decls(
    code: list[Tok],
    lo: int,
    hi: int,
    lines: list[str],
    comments_by_end: dict[int, list[Tok]],
    enclosing: list[str],
    in_type: bool,
    in_protocol: bool,
    default_vis: str,
    decls: list[dict],
    extensions: list[dict],
    imports: list[tuple[str, str | None, bool, int]],
) -> None:
    """Recursively parse Swift declarations in `code[lo:hi]`."""
    i = lo
    while i < hi:
        tk = code[i]

        # Skip `#if` / `#elseif` / `#else` / `#endif` directive headers
        if tk.kind == "HASH":
            i = _skip_hash_directive_line(code, i, hi)
            continue

        if tk.kind == "OP" and tk.val == ";":
            i += 1
            continue

        # Collect leading attributes and modifiers
        decl_start_col = code[i].col
        j, mods, attrs, first_line = _skip_attrs_and_mods(code, i, hi)
        if j >= hi:
            break

        cur = code[j]

        # Skip top-level control-flow statements (e.g. inside main.swift) so inner `let`/`var` don't leak as globals
        if not in_type and cur.kind == "KW" and cur.val in ("if", "guard", "for", "while", "switch", "do", "repeat"):
            k = j + 1
            while k < hi and not (code[k].kind == "OP" and code[k].val == "{"):
                if code[k].kind == "OP" and code[k].val in ("(", "["):
                    close = ")" if code[k].val == "(" else "]"
                    k = _find_matching(code, k, code[k].val, close, hi) + 1
                    continue
                k += 1
            if k < hi and code[k].kind == "OP" and code[k].val == "{":
                i = _find_matching(code, k, "{", "}", hi) + 1
                continue
            i = j + 1
            continue
        doc = _doc_before(comments_by_end, first_line)
        vis = "public" if in_protocol else _visibility_from_mods(mods, default_vis=default_vis)
        attr_names = [a[0] for a in attrs]
        anno_refs = [(a[0], a[1], a[2]) for a in attrs]

        # ------------------------------------------------------------------
        # import statement
        # ------------------------------------------------------------------
        if cur.kind == "KW" and cur.val == "import":
            is_testable = "testable" in attr_names
            k = j + 1
            if k < hi and (
                (code[k].kind == "KW" and code[k].val in _IMPORT_KINDS)
                or (code[k].kind == "IDENT" and code[k].val in _IMPORT_KINDS)
            ):
                k += 1
            if k < hi and code[k].kind == "IDENT":
                qname, k2, _ = _read_qualified_name(code, k, hi)
                parts = qname.split(".")
                mod_name = parts[0]
                sub_sym = ".".join(parts[1:]) if len(parts) > 1 else None
                imports.append((mod_name, sub_sym, is_testable, cur.line))
                i = k2
                continue
            i = j + 1
            continue

        # ------------------------------------------------------------------
        # Type declarations: class, struct, enum, actor, protocol
        # ------------------------------------------------------------------
        is_type_kw = (
            (cur.kind == "KW" and cur.val in ("class", "struct", "enum", "protocol"))
            or (
                cur.kind == "IDENT"
                and cur.val == "actor"
                and j + 1 < hi
                and code[j + 1].kind == "IDENT"
            )
        )
        if is_type_kw and j + 1 < hi and code[j + 1].kind == "IDENT":
            raw_kw = cur.val
            kind_map = {
                "class": "class",
                "struct": "struct",
                "enum": "enum",
                "actor": "class",
                "protocol": "trait",
            }
            sym_kind = kind_map[raw_kw]
            name_tok = code[j + 1]
            k = j + 2
            gen_params: set[str] = set()
            if k < hi and code[k].kind == "OP" and code[k].val == "<":
                end_a = _find_matching_angle(code, k, hi)
                if end_a is not None:
                    gen_params = _parse_generic_param_names(code, k, end_a)
                    k = end_a + 1
            supers: list[tuple[str, int, int]] = []
            if k < hi and code[k].kind == "OP" and code[k].val == ":":
                supers, k = _parse_inheritance_list(code, k + 1, hi)
            if k < hi and code[k].kind == "KW" and code[k].val == "where":
                k = _skip_where_clause(code, k, hi)
            # Advance to `{` if any tokens remain before brace
            while k < hi and not (code[k].kind == "OP" and code[k].val in ("{", ";")):
                k += 1
            sig_hi = k
            if k < hi and code[k].kind == "OP" and code[k].val == "{":
                end_b = _find_matching(code, k, "{", "}", hi)
                end_tok = code[end_b]
                child_decls: list[dict] = []
                _parse_block_decls(
                    code,
                    k + 1,
                    end_b,
                    lines,
                    comments_by_end,
                    enclosing=enclosing + [name_tok.val],
                    in_type=True,
                    in_protocol=(raw_kw == "protocol"),
                    default_vis="internal",
                    decls=child_decls,
                    extensions=extensions,
                    imports=imports,
                )
                decls.append({
                    "kind": sym_kind,
                    "raw_kw": raw_kw,
                    "name": name_tok.val,
                    "enclosing": list(enclosing),
                    "start": (first_line, decl_start_col),
                    "end": (end_tok.end_line, end_tok.end_col),
                    "name_pos": (name_tok.line, name_tok.col),
                    "name_span": (name_tok.line, name_tok.col, name_tok.end_col),
                    "is_def": True,
                    "sig": _sig_text(lines, cur.line, code[k].line, stop_before_brace=True),
                    "doc": doc,
                    "vis": vis,
                    "attrs": attrs,
                    "anno_refs": anno_refs,
                    "mods": mods,
                    "supers": supers,
                    "gen_params": gen_params,
                    "sig_range": (j, sig_hi),
                    "body_range": None,
                    "children": child_decls,
                })
                i = end_b + 1
                continue
            i = max(j + 1, k)
            continue

        # ------------------------------------------------------------------
        # extension TargetType[: Proto1, Proto2] [where ...] { ... }
        # ------------------------------------------------------------------
        if cur.kind == "KW" and cur.val == "extension" and j + 1 < hi and code[j + 1].kind == "IDENT":
            target_name, k, target_tok = _read_qualified_name(code, j + 1, hi)
            if k < hi and code[k].kind == "OP" and code[k].val == "<":
                end_a = _find_matching_angle(code, k, hi)
                if end_a is not None:
                    k = end_a + 1
            supers = []
            if k < hi and code[k].kind == "OP" and code[k].val == ":":
                supers, k = _parse_inheritance_list(code, k + 1, hi)
            if k < hi and code[k].kind == "KW" and code[k].val == "where":
                k = _skip_where_clause(code, k, hi)
            while k < hi and not (code[k].kind == "OP" and code[k].val in ("{", ";")):
                k += 1
            sig_hi = k
            if k < hi and code[k].kind == "OP" and code[k].val == "{":
                end_b = _find_matching(code, k, "{", "}", hi)
                ext_default_vis = _visibility_from_mods(mods, default_vis="internal")
                ext_members: list[dict] = []
                _parse_block_decls(
                    code,
                    k + 1,
                    end_b,
                    lines,
                    comments_by_end,
                    enclosing=[],
                    in_type=True,
                    in_protocol=False,
                    default_vis=ext_default_vis,
                    decls=ext_members,
                    extensions=extensions,
                    imports=imports,
                )
                extensions.append({
                    "target_name": target_name,
                    "target_tok": target_tok,
                    "enclosing": list(enclosing),
                    "supers": supers,
                    "sig_range": (j, sig_hi),
                    "members": ext_members,
                    "attrs": attrs,
                    "anno_refs": anno_refs,
                    "default_vis": ext_default_vis,
                })
                i = end_b + 1
                continue
            i = max(j + 1, k)
            continue

        # ------------------------------------------------------------------
        # typealias / associatedtype
        # ------------------------------------------------------------------
        if cur.kind == "KW" and cur.val in ("typealias", "associatedtype") and j + 1 < hi and code[j + 1].kind == "IDENT":
            name_tok = code[j + 1]
            k = j + 2
            gen_params = set()
            if k < hi and code[k].kind == "OP" and code[k].val == "<":
                end_a = _find_matching_angle(code, k, hi)
                if end_a is not None:
                    gen_params = _parse_generic_param_names(code, k, end_a)
                    k = end_a + 1
            if k < hi and code[k].kind == "OP" and code[k].val == ":":
                k = _skip_swift_type(code, k + 1, hi)
            if k < hi and code[k].kind == "OP" and code[k].val == "=":
                k = _skip_swift_type(code, k + 1, hi)
            if k < hi and code[k].kind == "KW" and code[k].val == "where":
                k = _skip_where_clause(code, k, hi)
            end_tok = code[max(j + 1, k - 1)]
            decls.append({
                "kind": "type_alias",
                "raw_kw": cur.val,
                "name": name_tok.val,
                "enclosing": list(enclosing),
                "start": (first_line, decl_start_col),
                "end": (end_tok.end_line, end_tok.end_col),
                "name_pos": (name_tok.line, name_tok.col),
                "name_span": (name_tok.line, name_tok.col, name_tok.end_col),
                "is_def": not in_protocol or cur.val == "typealias",
                "sig": _sig_text(lines, cur.line, end_tok.end_line, stop_before_brace=False),
                "doc": doc,
                "vis": vis,
                "attrs": attrs,
                "anno_refs": anno_refs,
                "mods": mods,
                "supers": [],
                "gen_params": gen_params,
                "sig_range": (j + 2, k),
                "body_range": None,
                "children": [],
            })
            i = k
            continue

        # ------------------------------------------------------------------
        # macro declaration (Swift 5.9+)
        # ------------------------------------------------------------------
        if cur.kind == "IDENT" and cur.val == "macro" and j + 1 < hi and code[j + 1].kind == "IDENT":
            name_tok = code[j + 1]
            k = j + 2
            gen_params = set()
            if k < hi and code[k].kind == "OP" and code[k].val == "<":
                end_a = _find_matching_angle(code, k, hi)
                if end_a is not None:
                    gen_params = _parse_generic_param_names(code, k, end_a)
                    k = end_a + 1
            if k < hi and code[k].kind == "OP" and code[k].val == "(":
                k = _find_matching(code, k, "(", ")", hi) + 1
            if k < hi and code[k].kind == "OP" and code[k].val == "->":
                k = _skip_swift_type(code, k + 1, hi)
            sig_hi = k
            # Optional `= #externalMacro(...)`
            if k < hi and code[k].kind == "OP" and code[k].val == "=":
                k += 1
                cur_line = code[k - 1].end_line
                while k < hi:
                    if code[k].kind == "OP" and code[k].val == ";":
                        k += 1
                        break
                    if code[k].kind == "OP" and code[k].val == "(":
                        k = _find_matching(code, k, "(", ")", hi) + 1
                        cur_line = code[min(k - 1, hi - 1)].end_line
                        continue
                    if code[k].line > cur_line:
                        break
                    cur_line = code[k].end_line
                    k += 1
            end_tok = code[max(j + 1, k - 1)]
            decls.append({
                "kind": "macro",
                "raw_kw": "macro",
                "name": name_tok.val,
                "enclosing": list(enclosing),
                "start": (first_line, decl_start_col),
                "end": (end_tok.end_line, end_tok.end_col),
                "name_pos": (name_tok.line, name_tok.col),
                "name_span": (name_tok.line, name_tok.col, name_tok.end_col),
                "is_def": True,
                "sig": _sig_text(lines, cur.line, end_tok.end_line, stop_before_brace=False),
                "doc": doc,
                "vis": vis,
                "attrs": attrs,
                "anno_refs": anno_refs,
                "mods": mods,
                "supers": [],
                "gen_params": gen_params,
                "sig_range": (j + 2, sig_hi),
                "body_range": None,
                "children": [],
            })
            i = k
            continue

        # ------------------------------------------------------------------
        # func / init / deinit / subscript
        # ------------------------------------------------------------------
        if cur.kind == "KW" and cur.val in ("func", "init", "deinit", "subscript"):
            raw_kw = cur.val
            if raw_kw == "func":
                if j + 1 >= hi:
                    i = j + 1
                    continue
                name_tok = code[j + 1]
                sym_name = name_tok.val
                sym_kind = "method" if in_type else "function"
                k = j + 2
            elif raw_kw == "init":
                name_tok = cur
                sym_name = "init"
                sym_kind = "constructor"
                k = j + 1
                if k < hi and code[k].kind == "OP" and code[k].val in ("?", "!"):
                    k += 1
            elif raw_kw == "deinit":
                name_tok = cur
                sym_name = "deinit"
                sym_kind = "destructor"
                k = j + 1
            else:  # subscript
                name_tok = cur
                sym_name = "subscript"
                sym_kind = "method"
                k = j + 1

            gen_params = set()
            if raw_kw != "deinit" and k < hi and code[k].kind == "OP" and code[k].val == "<":
                end_a = _find_matching_angle(code, k, hi)
                if end_a is not None:
                    gen_params = _parse_generic_param_names(code, k, end_a)
                    k = end_a + 1

            params: list[tuple[str, str]] = []
            if raw_kw != "deinit" and k < hi and code[k].kind == "OP" and code[k].val == "(":
                end_p = _find_matching(code, k, "(", ")", hi)
                params = _parse_swift_params(code, k + 1, end_p)
                k = end_p + 1

            # Optional `async`, `throws` / `throws(ErrorType)` / `rethrows`
            while k < hi and (
                (code[k].kind == "IDENT" and code[k].val == "async")
                or (code[k].kind == "KW" and code[k].val in ("throws", "rethrows"))
            ):
                k += 1
                if k < hi and code[k].kind == "OP" and code[k].val == "(":
                    k = _find_matching(code, k, "(", ")", hi) + 1

            # Optional return type `-> RetType`
            ret_type = ""
            if raw_kw != "deinit" and k < hi and code[k].kind == "OP" and code[k].val == "->":
                ret_lo = k + 1
                k = _skip_swift_type(code, ret_lo, hi)
                ret_type = _extract_primary_type_name(code, ret_lo, k)

            # Optional `where ...`
            if raw_kw != "deinit" and k < hi and code[k].kind == "KW" and code[k].val == "where":
                k = _skip_where_clause(code, k, hi)

            sig_hi = k
            body_range: tuple[int, int] | None = None
            is_def = False
            if k < hi and code[k].kind == "OP" and code[k].val == "{":
                end_b = _find_matching(code, k, "{", "}", hi)
                end_tok = code[end_b]
                if not in_protocol:
                    body_range = (k, end_b)
                    is_def = True
                sig_end_line = code[k].line
                i = end_b + 1
            else:
                end_tok = code[max(j, k - 1)]
                sig_end_line = end_tok.end_line
                i = max(j + 1, k)

            decls.append({
                "kind": sym_kind,
                "raw_kw": raw_kw,
                "name": sym_name,
                "enclosing": list(enclosing),
                "start": (first_line, decl_start_col),
                "end": (end_tok.end_line, end_tok.end_col),
                "name_pos": (name_tok.line, name_tok.col),
                "name_span": (name_tok.line, name_tok.col, name_tok.end_col),
                "is_def": is_def,
                "sig": _sig_text(lines, cur.line, sig_end_line, stop_before_brace=True),
                "doc": doc,
                "vis": vis,
                "attrs": attrs,
                "anno_refs": anno_refs,
                "mods": mods,
                "supers": [],
                "gen_params": gen_params,
                "params": params,
                "arity": len(params),
                "ret_type": ret_type,
                "sig_range": (j + 1, sig_hi),
                "body_range": body_range,
                "children": [],
            })
            continue

        # ------------------------------------------------------------------
        # Properties & variables: var / let
        # ------------------------------------------------------------------
        if cur.kind == "KW" and cur.val in ("var", "let"):
            var_kind = "field" if in_type else "variable"
            k = j + 1
            # Pattern binding list: `let a: Int = 1, b: String = "x"` or `var x: Int { ... }`
            while k < hi:
                # Tuple destructuring `let (a, b) = ...`
                if code[k].kind == "OP" and code[k].val == "(":
                    end_p = _find_matching(code, k, "(", ")", hi)
                    k = end_p + 1
                    if k < hi and code[k].kind == "OP" and code[k].val == ":":
                        k = _skip_swift_type(code, k + 1, hi)
                    if k < hi and code[k].kind == "OP" and code[k].val == "=":
                        k = _skip_expr_until_delim(code, k + 1, hi)
                    break
                if code[k].kind != "IDENT":
                    k += 1
                    break
                nt = code[k]
                k += 1
                sig_lo = k
                field_type = ""
                if k < hi and code[k].kind == "OP" and code[k].val == ":":
                    t_lo = k + 1
                    k = _skip_swift_type(code, t_lo, hi)
                    field_type = _extract_primary_type_name(code, t_lo, k)
                init_lo = k
                if k < hi and code[k].kind == "OP" and code[k].val == "=":
                    k = _skip_expr_until_delim(code, k + 1, hi)
                    if not field_type:
                        field_type = _infer_init_type(code, init_lo + 1, k)
                sig_hi = k
                body_range = None
                is_def = not in_protocol
                if k < hi and code[k].kind == "OP" and code[k].val == "{":
                    end_b = _find_matching(code, k, "{", "}", hi)
                    if not in_protocol:
                        body_range = (k, end_b)
                    end_tok = code[end_b]
                    k = end_b + 1
                else:
                    end_tok = code[max(j + 1, k - 1)]

                if nt.val != "_":
                    decls.append({
                        "kind": var_kind,
                        "raw_kw": cur.val,
                        "name": nt.val,
                        "enclosing": list(enclosing),
                        "start": (first_line, decl_start_col),
                        "end": (end_tok.end_line, end_tok.end_col),
                        "name_pos": (nt.line, nt.col),
                        "name_span": (nt.line, nt.col, nt.end_col),
                        "is_def": is_def,
                        "sig": _sig_text(lines, cur.line, end_tok.end_line if body_range is None else code[body_range[0]].line, stop_before_brace=True)[:180],
                        "doc": doc,
                        "vis": vis,
                        "attrs": attrs,
                        "anno_refs": anno_refs,
                        "mods": mods,
                        "supers": [],
                        "gen_params": set(),
                        "field_type": field_type,
                        "sig_range": (sig_lo, sig_hi),
                        "body_range": body_range,
                        "children": [],
                    })
                if k < hi and code[k].kind == "OP" and code[k].val == ",":
                    k += 1
                    continue
                break
            i = max(j + 1, k)
            continue

        # ------------------------------------------------------------------
        # Enum case: `[indirect] case a, b(Type), c = "val"`
        # ------------------------------------------------------------------
        if in_type and cur.kind == "KW" and cur.val == "case":
            k = j + 1
            while k < hi:
                if code[k].kind != "IDENT":
                    break
                ct = code[k]
                k += 1
                sig_lo = k
                if k < hi and code[k].kind == "OP" and code[k].val == "(":
                    end_p = _find_matching(code, k, "(", ")", hi)
                    k = end_p + 1
                sig_hi = k
                if k < hi and code[k].kind == "OP" and code[k].val == "=":
                    k = _skip_expr_until_delim(code, k + 1, hi)
                end_tok = code[max(j + 1, k - 1)]
                decls.append({
                    "kind": "enumerator",
                    "raw_kw": "case",
                    "name": ct.val,
                    "enclosing": list(enclosing),
                    "start": (ct.line, ct.col),
                    "end": (end_tok.end_line, end_tok.end_col),
                    "name_pos": (ct.line, ct.col),
                    "name_span": (ct.line, ct.col, ct.end_col),
                    "is_def": True,
                    "sig": _sig_text(lines, ct.line, end_tok.end_line, stop_before_brace=False)[:140],
                    "doc": doc,
                    "vis": vis,
                    "attrs": attrs,
                    "anno_refs": anno_refs,
                    "mods": mods,
                    "supers": [],
                    "gen_params": set(),
                    "sig_range": (sig_lo, sig_hi),
                    "body_range": None,
                    "children": [],
                })
                if k < hi and code[k].kind == "OP" and code[k].val == ",":
                    k += 1
                    continue
                break
            i = max(j + 1, k)
            continue

        # Skip unmatched balanced blocks at top level (e.g. top-level code in main.swift)
        if cur.kind == "OP" and cur.val == "{":
            i = _find_matching(code, j, "{", "}", hi) + 1
            continue
        i = max(i + 1, j + 1)


def _skip_expr_until_delim(code: list[Tok], idx: int, limit: int) -> int:
    """Advance past an initializer expression in `var`/`let`/`case` until `,`, `;`, `{` (observer), or newline."""
    if idx >= limit:
        return idx
    j = idx
    cur_line = code[idx].line
    while j < limit:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val in (",", ";"):
                break
            if tk.val == "(":
                j = _find_matching(code, j, "(", ")", limit) + 1
                cur_line = code[min(j - 1, limit - 1)].end_line
                continue
            if tk.val == "[":
                j = _find_matching(code, j, "[", "]", limit) + 1
                cur_line = code[min(j - 1, limit - 1)].end_line
                continue
            if tk.val == "{":
                # Could be a property observer `{ didSet ... }` after `= expr`, or a closure literal `= { ... }`
                if j == idx:
                    j = _find_matching(code, j, "{", "}", limit) + 1
                    cur_line = code[min(j - 1, limit - 1)].end_line
                    continue
                # If the block starts with `willSet` / `didSet` / `get` / `set`, stop so caller sees observer block
                if j + 1 < limit and code[j + 1].kind == "IDENT" and code[j + 1].val in ("willSet", "didSet", "get", "set"):
                    break
                # Otherwise trailing closure of initializer call `= Foo { ... }`
                j = _find_matching(code, j, "{", "}", limit) + 1
                cur_line = code[min(j - 1, limit - 1)].end_line
                continue
        if tk.line > cur_line:
            prev = code[j - 1]
            if not (prev.kind == "OP" and prev.val in _CONT_OPS) and not (tk.kind == "OP" and tk.val in (".", "?", "!")):
                break
        cur_line = tk.end_line
        j += 1
    return j


def _infer_init_type(code: list[Tok], lo: int, hi: int) -> str:
    """Heuristically infer type name from initializer `= TypeName(...)` or `= Mod.TypeName(...)`."""
    j = lo
    while j < hi and (
        (code[j].kind == "KW" and code[j].val == "try")
        or (code[j].kind == "IDENT" and code[j].val == "await")
        or (code[j].kind == "OP" and code[j].val in ("?", "!"))
    ):
        j += 1
    if j >= hi or code[j].kind != "IDENT":
        return ""
    qname, after, _ = _read_qualified_name(code, j, hi)
    if after < hi and code[after].kind == "OP" and code[after].val == "<":
        end_a = _find_matching_angle(code, after, hi)
        if end_a is not None:
            after = end_a + 1
    if after < hi and code[after].kind == "OP" and code[after].val == "(":
        return qname
    return ""


def _parse_swift_file(path: str, text: str) -> dict:
    """Parse one Swift file into tokens, imports, declarations, and extensions."""
    all_toks = tokenize_swift(text)
    comments_by_end: dict[int, list[Tok]] = defaultdict(list)
    code: list[Tok] = []
    for t in all_toks:
        if t.kind == "COMMENT":
            comments_by_end[t.end_line].append(t)
        else:
            code.append(t)

    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    decls: list[dict] = []
    extensions: list[dict] = []
    imports: list[tuple[str, str | None, bool, int]] = []
    _parse_block_decls(
        code,
        0,
        len(code),
        lines,
        comments_by_end,
        enclosing=[],
        in_type=False,
        in_protocol=False,
        default_vis="internal",
        decls=decls,
        extensions=extensions,
        imports=imports,
    )
    return {
        "path": path,
        "code": code,
        "lines": lines,
        "imports": imports,
        "decls": decls,
        "extensions": extensions,
    }


# ---------------------------------------------------------------------------
# Control-Flow Statement Extraction (for viewer.js buildCfgIR)
# ---------------------------------------------------------------------------

_SWIFT_ASSIGN_OPS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^="})
_SWIFT_MEMBER_BASE_KW = frozenset({"self", "Self", "super"})


def _join_hdr(toks: list[Tok], max_len: int = 120) -> str:
    """Join Swift tokens into a clean CFG header/expression string without spurious spaces."""
    if not toks:
        return ""
    parts: list[str] = [toks[0].val]
    for idx in range(1, len(toks)):
        prev = toks[idx - 1]
        cur = toks[idx]
        pv, cv = prev.val, cur.val
        adjacent = prev.end_line == cur.line and prev.end_col == cur.col

        no_space = False
        if pv in ("..<", "...") or cv in ("..<", "..."):
            no_space = True
        elif pv in (".", "(", "["):
            no_space = True
        elif cv in (")", "]", ",", ";", ":"):
            no_space = True
        elif cv == "." and (
            prev.kind in ("IDENT", "NUM", "STR")
            or (prev.kind == "KW" and pv in _SWIFT_MEMBER_BASE_KW)
            or pv in (")", "]", "?", "!")
        ):
            no_space = True
        elif cv in ("(", "[") and (
            prev.kind == "IDENT"
            or (prev.kind == "KW" and pv in ("self", "super", "init", "subscript"))
            or pv in (")", "]", "?", "!")
            or (pv == ">" and adjacent)
        ):
            no_space = True
        elif cv in ("?", "!") and adjacent and (
            prev.kind in ("IDENT", "NUM", "STR")
            or (prev.kind == "KW" and pv in _SWIFT_MEMBER_BASE_KW)
            or pv in (")", "]", ">")
        ):
            no_space = True
        elif pv in ("!", "-", "+", "~", "&") and adjacent:
            prev2 = toks[idx - 2] if idx >= 2 else None
            is_prefix = (
                prev2 is None
                or prev2.kind == "KW"
                or (prev2.kind == "OP" and prev2.val not in (")", "]", "?", "!"))
            )
            if is_prefix:
                no_space = True

        if not no_space:
            parts.append(" ")
        parts.append(cv)
    return "".join(parts).strip()[:max_len]


def _extract_statements(code: list[Tok], body_start: int, body_end: int) -> list[list]:
    """Extract structured control-flow and call statements inside a Swift `{ ... }` body.

    Capped at 200 statements per function. Emits `parts.head`, `parts.expr`, and `parts.callee`
    matching `lantern/viewer/viewer.js`'s `buildCfgIR`.
    """
    stmts: list[list] = []
    n = min(body_end, len(code) - 1)
    cap = 200

    def _emit(sl: int, el: int, kind: str, parent: int | None, parts: dict) -> int | None:
        if len(stmts) >= cap:
            return None
        idx = len(stmts)
        stmts.append([sl, el, kind, parent, parts])
        return idx

    def _find_ctrl_brace(start_j: int, hi: int) -> int | None:
        j = start_j
        while j < hi:
            tk = code[j]
            if tk.kind == "OP" and tk.val == "(":
                j = _find_matching(code, j, "(", ")", hi) + 1
                continue
            if tk.kind == "OP" and tk.val == "[":
                j = _find_matching(code, j, "[", "]", hi) + 1
                continue
            if tk.kind == "OP" and tk.val == "{":
                end_b = _find_matching(code, j, "{", "}", hi)
                nxt = code[end_b + 1] if end_b + 1 < hi else None
                if (
                    nxt is not None
                    and nxt.line == code[end_b].end_line
                    and nxt.kind == "OP"
                    and nxt.val in ("{", ",", "&&", "||", ".", "==", "!=")
                ):
                    j = end_b + 1
                    continue
                return j
            j += 1
        return None

    def _find_guard_else(start_j: int, hi: int) -> int | None:
        j = start_j
        while j < hi:
            tk = code[j]
            if tk.kind == "OP" and tk.val == "(":
                j = _find_matching(code, j, "(", ")", hi) + 1
                continue
            if tk.kind == "OP" and tk.val == "[":
                j = _find_matching(code, j, "[", "]", hi) + 1
                continue
            if tk.kind == "OP" and tk.val == "{":
                j = _find_matching(code, j, "{", "}", hi) + 1
                continue
            if tk.kind == "KW" and tk.val == "else":
                return j
            j += 1
        return None

    def _scan_expr_end(start_j: int, hi: int, start_line: int) -> int:
        j = start_j
        cur_line = start_line
        while j < hi:
            tk = code[j]
            if tk.kind == "OP" and tk.val == ";":
                break
            if tk.kind == "OP" and tk.val == "}":
                break
            if tk.kind == "KW" and tk.val in ("case", "default") and tk.line > cur_line:
                break
            if tk.kind == "OP" and tk.val == "(":
                j = _find_matching(code, j, "(", ")", hi) + 1
                cur_line = code[min(j - 1, hi - 1)].end_line
                continue
            if tk.kind == "OP" and tk.val == "[":
                j = _find_matching(code, j, "[", "]", hi) + 1
                cur_line = code[min(j - 1, hi - 1)].end_line
                continue
            if tk.kind == "OP" and tk.val == "{":
                j = _find_matching(code, j, "{", "}", hi) + 1
                cur_line = code[min(j - 1, hi - 1)].end_line
                continue
            if tk.line > cur_line:
                prev = code[j - 1]
                if not (prev.kind == "OP" and prev.val in _CONT_OPS):
                    break
            cur_line = tk.end_line
            j += 1
        return j

    def _parse_if_chain(k: int, hi: int, parent: int | None) -> int:
        t = code[k]
        sl = t.line
        brace = _find_ctrl_brace(k + 1, hi)
        if brace is None:
            return k + 1
        end_b = _find_matching(code, brace, "{", "}", hi)
        hdr = _join_hdr(code[k + 1:brace])
        if_sid = _emit(sl, code[end_b].end_line, "if", parent, {"head": hdr} if hdr else {})
        if if_sid is not None:
            _walk_block(brace + 1, min(end_b, hi), if_sid)
        nxt = end_b + 1
        if nxt < hi and code[nxt].kind == "KW" and code[nxt].val == "else":
            else_tok = code[nxt]
            if nxt + 1 < hi and code[nxt + 1].kind == "KW" and code[nxt + 1].val == "if":
                else_sid = _emit(else_tok.line, else_tok.end_line, "else", if_sid, {}) if if_sid is not None else None
                after = _parse_if_chain(nxt + 1, hi, else_sid)
                end_el = code[max(nxt + 1, after - 1)].end_line
                if else_sid is not None:
                    stmts[else_sid][1] = end_el
                if if_sid is not None:
                    stmts[if_sid][1] = end_el
                return after
            if nxt + 1 < hi and code[nxt + 1].kind == "OP" and code[nxt + 1].val == "{":
                end_eb = _find_matching(code, nxt + 1, "{", "}", hi)
                else_sid = _emit(else_tok.line, code[end_eb].end_line, "else", if_sid, {}) if if_sid is not None else None
                if else_sid is not None:
                    _walk_block(nxt + 2, min(end_eb, hi), else_sid)
                if if_sid is not None:
                    stmts[if_sid][1] = code[end_eb].end_line
                return end_eb + 1
        return nxt

    def _walk_switch_body(lo: int, hi: int, sw_sid: int | None) -> None:
        """Partition a `switch` body into `case` / `default` children."""
        # Locate top-level `case` and `default` tokens
        labels: list[tuple[int, int]] = []  # (kw_idx, colon_idx)
        j = lo
        while j < hi:
            tk = code[j]
            if tk.kind == "HASH":
                j = _skip_hash_directive_line(code, j, hi)
                continue
            if tk.kind == "OP" and tk.val in ("{", "(", "["):
                close = {"{": "}", "(": ")", "[": "]"}[tk.val]
                j = _find_matching(code, j, tk.val, close, hi) + 1
                continue
            if tk.kind == "KW" and tk.val in ("case", "default"):
                # Scan to top-level `:`
                c = j + 1
                while c < hi:
                    if code[c].kind == "OP" and code[c].val in ("(", "[", "{"):
                        close = {"{": "}", "(": ")", "[": "]"}[code[c].val]
                        c = _find_matching(code, c, code[c].val, close, hi) + 1
                        continue
                    if code[c].kind == "OP" and code[c].val == ":":
                        labels.append((j, c))
                        j = c + 1
                        break
                    c += 1
                else:
                    j += 1
                continue
            j += 1

        for idx_l, (kw_idx, colon_idx) in enumerate(labels):
            body_lo = colon_idx + 1
            body_hi = labels[idx_l + 1][0] if idx_l + 1 < len(labels) else hi
            kw = code[kw_idx].val
            hdr = "default" if kw == "default" else _join_hdr(code[kw_idx + 1:colon_idx])
            end_line = code[max(kw_idx, body_hi - 1)].end_line
            c_sid = _emit(code[kw_idx].line, end_line, "case", sw_sid, {"head": hdr or kw})
            if c_sid is not None:
                _walk_block(body_lo, body_hi, c_sid)

    def _walk_block(lo: int, hi: int, parent: int | None) -> None:
        k = lo
        while k < hi and len(stmts) < cap:
            t = code[k]

            if t.kind == "HASH":
                k = _skip_hash_directive_line(code, k, hi)
                continue

            # Skip statement label `outer: for ...`
            if (
                t.kind == "IDENT"
                and k + 2 < hi
                and code[k + 1].kind == "OP"
                and code[k + 1].val == ":"
                and code[k + 2].kind == "KW"
                and code[k + 2].val in ("for", "while", "repeat", "switch", "if", "do")
            ):
                k += 2
                continue

            # if / else if / else
            if t.kind == "KW" and t.val == "if":
                k = _parse_if_chain(k, hi, parent)
                continue

            # guard <cond> else { <early-exit> } -> emitted as "if" with "guard " + cond
            if t.kind == "KW" and t.val == "guard":
                else_idx = _find_guard_else(k + 1, hi)
                if else_idx is not None and else_idx + 1 < hi and code[else_idx + 1].kind == "OP" and code[else_idx + 1].val == "{":
                    end_b = _find_matching(code, else_idx + 1, "{", "}", hi)
                    cond = _join_hdr(code[k + 1:else_idx])
                    hdr = f"guard {cond}".strip()
                    g_sid = _emit(t.line, code[end_b].end_line, "if", parent, {"head": hdr, "guard": True})
                    if g_sid is not None:
                        _walk_block(else_idx + 2, min(end_b, hi), g_sid)
                    k = end_b + 1
                    continue
                k += 1
                continue

            # for ... in ... { ... } -> "range_for"
            if t.kind == "KW" and t.val == "for":
                brace = _find_ctrl_brace(k + 1, hi)
                if brace is not None:
                    end_b = _find_matching(code, brace, "{", "}", hi)
                    hdr = _join_hdr(code[k + 1:brace])
                    sid = _emit(t.line, code[end_b].end_line, "range_for", parent, {"head": hdr} if hdr else {})
                    if sid is not None:
                        _walk_block(brace + 1, min(end_b, hi), sid)
                    k = end_b + 1
                    continue
                k += 1
                continue

            # while <cond> { ... }
            if t.kind == "KW" and t.val == "while":
                brace = _find_ctrl_brace(k + 1, hi)
                if brace is not None:
                    end_b = _find_matching(code, brace, "{", "}", hi)
                    hdr = _join_hdr(code[k + 1:brace])
                    sid = _emit(t.line, code[end_b].end_line, "while", parent, {"head": hdr} if hdr else {})
                    if sid is not None:
                        _walk_block(brace + 1, min(end_b, hi), sid)
                    k = end_b + 1
                    continue
                k += 1
                continue

            # repeat { ... } while <cond> -> "do"
            if t.kind == "KW" and t.val == "repeat" and k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "{":
                end_b = _find_matching(code, k + 1, "{", "}", hi)
                nxt = end_b + 1
                hdr = ""
                el = code[end_b].end_line
                if nxt < hi and code[nxt].kind == "KW" and code[nxt].val == "while":
                    cond_end = _scan_expr_end(nxt + 1, hi, code[nxt].line)
                    hdr = _join_hdr(code[nxt + 1:cond_end])
                    el = code[max(nxt, cond_end - 1)].end_line
                    nxt = cond_end
                sid = _emit(t.line, el, "do", parent, {"head": hdr} if hdr else {})
                if sid is not None:
                    _walk_block(k + 2, min(end_b, hi), sid)
                k = nxt
                continue

            # switch <expr> { case ...: ... default: ... }
            if t.kind == "KW" and t.val == "switch":
                brace = _find_ctrl_brace(k + 1, hi)
                if brace is not None:
                    end_b = _find_matching(code, brace, "{", "}", hi)
                    hdr = _join_hdr(code[k + 1:brace])
                    sw_sid = _emit(t.line, code[end_b].end_line, "switch", parent, {"head": hdr} if hdr else {})
                    if sw_sid is not None:
                        _walk_switch_body(brace + 1, min(end_b, hi), sw_sid)
                    k = end_b + 1
                    continue
                k += 1
                continue

            # do { ... } catch [pat] { ... } -> "try" + child "catch"
            if t.kind == "KW" and t.val == "do" and k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "{":
                end_b = _find_matching(code, k + 1, "{", "}", hi)
                try_sid = _emit(t.line, code[end_b].end_line, "try", parent, {"head": "do"})
                if try_sid is not None:
                    _walk_block(k + 2, min(end_b, hi), try_sid)
                nxt = end_b + 1
                while nxt < hi and code[nxt].kind == "KW" and code[nxt].val == "catch":
                    c_brace = _find_ctrl_brace(nxt + 1, hi)
                    if c_brace is None:
                        break
                    c_end = _find_matching(code, c_brace, "{", "}", hi)
                    c_hdr = _join_hdr(code[nxt + 1:c_brace])
                    c_sid = _emit(
                        code[nxt].line,
                        code[c_end].end_line,
                        "catch",
                        try_sid,
                        {"head": c_hdr} if c_hdr else {},
                    ) if try_sid is not None else None
                    if c_sid is not None:
                        _walk_block(c_brace + 1, min(c_end, hi), c_sid)
                    if try_sid is not None:
                        stmts[try_sid][1] = code[c_end].end_line
                    nxt = c_end + 1
                k = nxt
                continue

            # return / throw / break / continue
            if t.kind == "KW" and t.val in ("return", "throw", "break", "continue"):
                end_j = _scan_expr_end(k + 1, hi, t.line)
                el = code[max(k, end_j - 1)].end_line
                txt = _join_hdr(code[k + 1:end_j])
                _emit(t.line, el, t.val, parent, {"expr": txt} if txt else {})
                k = max(k + 1, end_j)
                continue

            # Skip nested function/type definitions inside bodies
            if t.kind == "KW" and t.val in ("func", "class", "struct", "enum"):
                brace = _find_ctrl_brace(k + 1, hi)
                if brace is not None:
                    k = _find_matching(code, brace, "{", "}", hi) + 1
                    continue

            # Skip stray separators / closers
            if t.kind == "OP" and t.val in (";", "}"):
                k += 1
                continue

            # defer { ... } -> walk deferred block so its statements appear in CFG
            if t.kind == "KW" and t.val == "defer" and k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "{":
                end_b = _find_matching(code, k + 1, "{", "}", hi)
                _walk_block(k + 2, min(end_b, hi), parent)
                k = end_b + 1
                continue

            # Simple body statements: calls, declarations (`let`/`var`), assignments, or expressions
            end_j = _scan_expr_end(k, hi, t.line)
            if end_j <= k:
                k += 1
                continue
            next_k = end_j + 1 if end_j < hi and code[end_j].kind == "OP" and code[end_j].val == ";" else end_j
            stmt_toks = code[k:end_j]
            sl = code[k].line
            el = code[end_j - 1].end_line

            # Scan statement for top-level call expressions (`fn(...)`, `obj.method(...)`, `fn<T>(...)`)
            emitted_call = False
            cj = k
            while cj < end_j and len(stmts) < cap:
                ct = code[cj]
                if ct.kind == "OP" and ct.val == "{":
                    cj = _find_matching(code, cj, "{", "}", end_j) + 1
                    continue
                if ct.kind == "IDENT":
                    call_p = None
                    if cj + 1 < end_j and code[cj + 1].kind == "OP" and code[cj + 1].val == "(":
                        call_p = cj + 1
                    elif cj + 1 < end_j and code[cj + 1].kind == "OP" and code[cj + 1].val == "<":
                        end_a = _find_matching_angle(code, cj + 1, end_j)
                        if end_a is not None and end_a + 1 < end_j and code[end_a + 1].kind == "OP" and code[end_a + 1].val == "(":
                            call_p = end_a + 1
                    if call_p is not None:
                        end_p = _find_matching(code, call_p, "(", ")", end_j)
                        callee = ct.val
                        if (
                            cj >= k + 2
                            and code[cj - 1].kind == "OP"
                            and code[cj - 1].val == "."
                            and (
                                code[cj - 2].kind == "IDENT"
                                or (code[cj - 2].kind == "KW" and code[cj - 2].val in ("self", "super"))
                            )
                        ):
                            callee = code[cj - 2].val + "." + callee
                        _emit(ct.line, code[end_p].end_line, "call", parent, {"callee": callee})
                        emitted_call = True
                        cj = end_p + 1
                        continue
                cj += 1

            if not emitted_call:
                summary = _join_hdr(stmt_toks, max_len=100)
                if summary:
                    if t.kind == "KW" and t.val in ("let", "var"):
                        _emit(sl, el, "decl", parent, {"head": summary, "text": summary})
                    else:
                        assign_idx: int | None = None
                        aj = k
                        while aj < end_j:
                            at = code[aj]
                            if at.kind == "OP" and at.val in ("(", "[", "{"):
                                close = {"(": ")", "[": "]", "{": "}"}[at.val]
                                aj = _find_matching(code, aj, at.val, close, end_j) + 1
                                continue
                            if at.kind == "OP" and at.val in _SWIFT_ASSIGN_OPS:
                                assign_idx = aj
                                break
                            aj += 1
                        if assign_idx is not None and assign_idx > k:
                            lhs = _join_hdr(code[k:assign_idx], max_len=60)
                            parts = {"lhs": lhs, "head": summary, "text": summary} if lhs else {"head": summary, "text": summary}
                            _emit(sl, el, "assign", parent, parts)
                        else:
                            _emit(sl, el, "expr", parent, {"head": summary, "text": summary})

            k = next_k

    _walk_block(body_start + 1, n, None)
    return stmts


# ---------------------------------------------------------------------------
# Local Variable Type Inference Inside Function Bodies
# ---------------------------------------------------------------------------

def _collect_local_var_types(
    code: list[Tok],
    b_lo: int,
    b_hi: int,
    resolve_type_fn,
    resolve_value_type_fn,
) -> tuple[dict[str, str], set[str]]:
    """Scan a function body for local `let`/`var` bindings.

    Returns `(var_types, local_names)` where `var_types[name] = type_key` and `local_names`
    tracks all declared local variable names so they don't falsely shadow module globals.
    """
    var_types: dict[str, str] = {}
    local_names: set[str] = set()
    j = b_lo + 1
    while j < b_hi:
        tk = code[j]
        if tk.kind == "KW" and tk.val in ("let", "var") and j + 1 < b_hi and code[j + 1].kind == "IDENT":
            vname = code[j + 1].val
            if vname != "_":
                local_names.add(vname)
                k = j + 2
                tkey = None
                if k < b_hi and code[k].kind == "OP" and code[k].val == ":":
                    t_end = _skip_swift_type(code, k + 1, b_hi)
                    tname = _extract_primary_type_name(code, k + 1, t_end)
                    if tname:
                        tkey = resolve_type_fn(tname)
                    k = t_end
                if tkey is None and k < b_hi and code[k].kind == "OP" and code[k].val == "=":
                    expr_end = _skip_expr_until_delim(code, k + 1, b_hi)
                    inferred = _infer_init_type(code, k + 1, expr_end)
                    if inferred:
                        tkey = resolve_type_fn(inferred)
                    if tkey is None:
                        tkey = resolve_value_type_fn(code, k + 1, expr_end, var_types)
                if tkey:
                    var_types[vname] = tkey
        j += 1
    return var_types, local_names


def _is_swift_call_after(code: list[Tok], idx: int, limit: int) -> tuple[bool, int | None]:
    """Return `(is_call, open_paren_idx)` when `code[idx]` is followed by `(...)` or `<...>(...)`."""
    nxt = idx + 1
    if nxt >= limit or code[nxt].kind != "OP":
        return False, None
    if code[nxt].val == "(":
        return True, nxt
    if code[nxt].val == "<":
        end_a = _find_matching_angle(code, nxt, limit)
        if end_a is not None and end_a + 1 < limit and code[end_a + 1].kind == "OP" and code[end_a + 1].val == "(":
            return True, end_a + 1
    return False, None


# ---------------------------------------------------------------------------
# Main Backend Entry Point
# ---------------------------------------------------------------------------

def run(repo: str, cfg, files: list[str], log=print) -> IndexData:
    """Index Swift files in `repo` and return an IndexData instance."""
    data = IndexData(indexer=SOURCE_NAME)
    if not files:
        return data

    targets = _discover_swift_targets(repo)

    # Pass 1: Read and parse all Swift files
    parsed_files: dict[str, dict] = {}
    file_module: dict[str, str] = {}
    file_is_test: dict[str, bool] = {}
    mod_files: dict[str, list[str]] = defaultdict(list)

    for p in files:
        full = os.path.join(repo, p)
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            data.warnings.append(f"{p}: could not read ({e})")
            continue
        data.paths.add(p)
        pf = _parse_swift_file(p, text)
        parsed_files[p] = pf
        mod, is_test = _infer_module_for_file(p, repo, targets)
        file_module[p] = mod
        file_is_test[p] = is_test
        mod_files[mod].append(p)

    # Primary representative file per module for `includes` edges
    mod_primary: dict[str, str] = {}
    for mod, flist in mod_files.items():
        non_test = [x for x in flist if not file_is_test.get(x, False)]
        mod_primary[mod] = min(non_test) if non_test else min(flist)

    # Pass 2a: Register all non-extension declarations (and nested types/members)
    used_keys: set[str] = set()
    # Symbol lookup tables
    mod_types: dict[str, dict[str, str]] = defaultdict(dict)            # mod -> simple type name -> key
    mod_type_vis: dict[str, str] = {}                                    # key -> vis
    mod_top_syms: dict[str, dict[str, list[tuple[int | None, str]]]] = defaultdict(lambda: defaultdict(list))
    file_private_syms: dict[str, dict[str, str]] = defaultdict(dict)     # path -> name -> key
    type_nested: dict[str, dict[str, str]] = defaultdict(dict)           # type_key -> nested_name -> key
    type_members: dict[str, dict[str, list[tuple[int | None, str]]]] = defaultdict(lambda: defaultdict(list))
    type_ctors: dict[str, list[tuple[int | None, str]]] = defaultdict(list)
    type_supers: dict[str, list[str]] = defaultdict(list)
    type_field_types: dict[str, dict[str, str]] = defaultdict(dict)
    type_method_ret_types: dict[str, dict[str, str]] = defaultdict(dict)
    top_fn_ret_types: dict[str, str] = {}                                # fn_key -> ret_type_key

    # Track registered declarations for Pass 3: (path, decl_dict, sym_key, parent_key, enclosing_keys)
    registered_decls: list[tuple[str, dict, str, str | None, list[str]]] = []
    # Track resolved extensions for Pass 3: (path, ext_dict, target_key_or_None)
    resolved_extensions: list[tuple[str, dict, str | None]] = []
    # Track XCTestCase / @Suite / @Test metadata
    xctest_type_keys: set[str] = set()
    suite_type_keys: set[str] = set()
    sym_test_scope: set[str] = set()
    test_case_entries: list[tuple[str, dict, str, str | None]] = []  # (path, decl, skey, parent_key)

    def _alloc_key(base_key: str, path: str, line: int, col: int) -> str:
        if base_key not in used_keys:
            used_keys.add(base_key)
            return base_key
        cand = f"{base_key}@{path}:{line}"
        if cand not in used_keys:
            used_keys.add(cand)
            return cand
        cand2 = f"{cand}:{col}"
        used_keys.add(cand2)
        return cand2

    def _register_decl(
        path: str,
        mod: str,
        d: dict,
        parent_key: str | None,
        parent_qname: str | None,
        enclosing_keys: list[str],
        in_test_ctx: bool,
    ) -> str:
        name = d["name"]
        nl, nc, n_end_c = d["name_span"]
        if parent_key is not None and parent_qname is not None:
            base_key = f"{parent_key}.{name}"
            qname = f"{parent_qname}.{name}"
        else:
            qual = ".".join(d["enclosing"] + [name]) if d.get("enclosing") else name
            base_key = f"swift:{mod}:{qual}"
            qname = f"{mod}.{qual}"

        key = _alloc_key(base_key, path, d["start"][0], d["start"][1])
        rec = SymbolRec(
            key=key,
            name=name,
            qualified_name=qname,
            kind=d["kind"],
            path=path,
            start=d["start"],
            end=d["end"],
            name_pos=d["name_pos"],
            is_definition=d["is_def"],
            parent_key=parent_key,
            display_name=d["sig"],
            signature=d["sig"],
            documentation=d["doc"],
        )
        data.add_symbol(rec)
        data.occurrences.add(
            OccRec(key, path, nl, nc, nl, n_end_c, "definition" if d["is_def"] else "declaration", parent_key)
        )

        vis = d["vis"]
        mod_type_vis[key] = vis
        data.facts.append(FactRec("visibility", vis, path=path, line=d["start"][0], symbol_key=key, source=SOURCE_NAME))

        attr_names = {a[0].rsplit(".", 1)[-1] for a in d.get("attrs") or ()}
        is_type_decl = d["kind"] in ("class", "struct", "enum", "trait", "type_alias")
        is_suite = "Suite" in attr_names
        is_direct_xctest = any(sn.rsplit(".", 1)[-1] == "XCTestCase" for sn, _, _ in d.get("supers") or ())
        if is_suite and is_type_decl:
            suite_type_keys.add(key)
        if is_direct_xctest and is_type_decl:
            xctest_type_keys.add(key)

        decl_in_test = in_test_ctx or is_suite or is_direct_xctest or ("Test" in attr_names)
        if decl_in_test:
            sym_test_scope.add(key)

        # Entry point facts (@main, @UIApplicationMain, @NSApplicationMain)
        if not decl_in_test:
            for ea in _ENTRY_ATTRS:
                if ea in attr_names:
                    data.facts.append(
                        FactRec(
                            "entry_point",
                            json.dumps({"kind": "main", "reason": f"Swift @{ea} entry point"}),
                            path=path,
                            line=d["start"][0],
                            symbol_key=key,
                            source=SOURCE_NAME,
                        )
                    )
                    break

        # Index into symbol lookup tables
        if parent_key is None:
            if vis == "private":
                file_private_syms[path][name] = key
            if is_type_decl:
                if vis != "private" or name not in mod_types[mod]:
                    mod_types[mod][name] = key
            arity = d.get("arity") if d["kind"] in ("function", "method", "constructor") else None
            mod_top_syms[mod][name].append((arity, key))
        else:
            if is_type_decl:
                type_nested[parent_key][name] = key
            if d["kind"] == "constructor":
                type_ctors[parent_key].append((d.get("arity"), key))
                type_members[parent_key]["init"].append((d.get("arity"), key))
            else:
                arity = d.get("arity") if d["kind"] in ("method", "function") else None
                type_members[parent_key][name].append((arity, key))

        cur_enclosing = enclosing_keys + ([key] if is_type_decl else [])
        registered_decls.append((path, d, key, parent_key, cur_enclosing))

        # Recurse into children
        for ch in d.get("children") or ():
            _register_decl(path, mod, ch, key, qname, cur_enclosing, decl_in_test)
        return key

    for p in sorted(parsed_files):
        pf = parsed_files[p]
        mod = file_module[p]
        is_test_file = file_is_test[p]
        for d in pf["decls"]:
            _register_decl(p, mod, d, None, None, [], is_test_file)

        # Top-level main.swift entry point
        if os.path.basename(p) == "main.swift" and not is_test_file:
            data.facts.append(
                FactRec(
                    "entry_point",
                    json.dumps({"kind": "main", "reason": "Swift main.swift entry point"}),
                    path=p,
                    line=1,
                    symbol_key=None,
                    source=SOURCE_NAME,
                )
            )

    # Helper to build import environment per file
    file_imports: dict[str, dict] = {}
    for p in sorted(parsed_files):
        pf = parsed_files[p]
        cur_mod = file_module[p]
        imported_mods: dict[str, bool] = {}  # mod_name -> is_testable
        specific_imports: dict[str, tuple[str, str, bool]] = {}  # sym_name -> (mod_name, sub_path, is_testable)
        for imp_mod, sub_sym, is_testable, imp_line in pf["imports"]:
            if imp_mod in mod_files:
                prev_testable = imported_mods.get(imp_mod, False)
                imported_mods[imp_mod] = prev_testable or is_testable
                if sub_sym:
                    specific_imports[sub_sym.rsplit(".", 1)[-1]] = (imp_mod, sub_sym, is_testable)
                dst_file = mod_primary.get(imp_mod)
                if dst_file and dst_file != p and imp_mod != cur_mod:
                    data.relationships.add(RelRec("includes", src_path=p, dst_path=dst_file, site_path=p, site_line=imp_line))
            else:
                data.facts.append(FactRec("external_use", imp_mod, path=p, line=imp_line, source=SOURCE_NAME))
        file_imports[p] = {
            "mod": cur_mod,
            "path": p,
            "imported_mods": imported_mods,
            "specific_imports": specific_imports,
        }

    def _is_visible_from(sym_key: str, src_mod: str, dst_mod: str, is_testable: bool, src_path: str) -> bool:
        vis = mod_type_vis.get(sym_key, "internal")
        if src_mod == dst_mod:
            if vis == "private":
                rec = data.symbols.get(sym_key)
                return rec is not None and rec.path == src_path
            return True
        if vis == "public":
            return True
        if vis == "internal" and is_testable:
            return True
        return False

    def _resolve_dotted_from_type(start_key: str, rest: list[str]) -> str | None:
        cur_k = start_key
        for part in rest:
            nxt = type_nested.get(cur_k, {}).get(part)
            if not nxt:
                return None
            cur_k = nxt
        return cur_k

    def _resolve_type(name: str, env: dict, enclosing_keys: list[str]) -> str | None:
        if not name or name in SWIFT_BUILTINS:
            return None
        cur_mod = env["mod"]
        cur_path = env["path"]
        parts = name.split(".")

        # Module-qualified: `OtherMod.TypeName[.Inner]`
        if len(parts) >= 2 and (parts[0] == cur_mod or parts[0] in env["imported_mods"]):
            tmod = parts[0]
            testable = True if tmod == cur_mod else env["imported_mods"][tmod]
            base = mod_types.get(tmod, {}).get(parts[1])
            if base and _is_visible_from(base, cur_mod, tmod, testable, cur_path):
                return _resolve_dotted_from_type(base, parts[2:]) if len(parts) > 2 else base

        first, rest = parts[0], parts[1:]

        # Enclosing types' nested types (innermost first)
        for ek in reversed(enclosing_keys):
            nk = type_nested.get(ek, {}).get(first)
            if nk:
                return _resolve_dotted_from_type(nk, rest) if rest else nk
            rec = data.symbols.get(ek)
            if rec and rec.name == first:
                return _resolve_dotted_from_type(ek, rest) if rest else ek

        # Same-file private type
        fp = file_private_syms.get(cur_path, {}).get(first)
        if fp and data.symbols[fp].kind in ("class", "struct", "enum", "trait", "type_alias"):
            return _resolve_dotted_from_type(fp, rest) if rest else fp

        # Current module type
        cm = mod_types.get(cur_mod, {}).get(first)
        if cm and _is_visible_from(cm, cur_mod, cur_mod, True, cur_path):
            return _resolve_dotted_from_type(cm, rest) if rest else cm

        # Specific imported symbol (`import struct Mod.Foo`)
        if first in env["specific_imports"]:
            smod, ssub, stestable = env["specific_imports"][first]
            sparts = ssub.split(".")
            base = mod_types.get(smod, {}).get(sparts[0])
            if base and _is_visible_from(base, cur_mod, smod, stestable, cur_path):
                hit = _resolve_dotted_from_type(base, sparts[1:] + rest)
                if hit:
                    return hit

        # Imported modules
        for imod, itestable in env["imported_mods"].items():
            hit = mod_types.get(imod, {}).get(first)
            if hit and _is_visible_from(hit, cur_mod, imod, itestable, cur_path):
                return _resolve_dotted_from_type(hit, rest) if rest else hit

        return None

    # Pass 2b: Resolve `extension` targets and attach their members to the extended type!
    for p in sorted(parsed_files):
        pf = parsed_files[p]
        env = file_imports[p]
        mod = file_module[p]
        is_test_file = file_is_test[p]
        for ext in pf["extensions"]:
            target_key = _resolve_type(ext["target_name"], env, [])
            resolved_extensions.append((p, ext, target_key))
            if target_key is not None:
                t_rec = data.symbols[target_key]
                ttok = ext["target_tok"]
                if ttok is not None:
                    data.occurrences.add(
                        OccRec(target_key, p, ttok.line, ttok.col, ttok.end_line, ttok.end_col, "reference", target_key)
                    )
                ext_in_test = is_test_file or (target_key in sym_test_scope)
                for m in ext["members"]:
                    _register_decl(p, mod, m, target_key, t_rec.qualified_name, [target_key], ext_in_test)
            else:
                # Extension on an external/stdlib type (e.g. `extension String`): still register members!
                tname = ext["target_name"]
                for m in ext["members"]:
                    m_copy = dict(m)
                    m_copy["enclosing"] = [tname] + list(m.get("enclosing") or [])
                    _register_decl(p, mod, m_copy, None, None, [], is_test_file)

    # Pass 3a: Resolve supertypes / conformances (including from extensions), field types, and return types
    inherit_sites: set[tuple[str, str, int, int]] = set()

    for path, d, skey, parent_key, enclosing_keys in registered_decls:
        env = file_imports[path]
        if d["kind"] in ("class", "struct", "enum", "trait"):
            for sname, sline, scol in d.get("supers") or ():
                sup_k = _resolve_type(sname, env, enclosing_keys)
                if sup_k and sup_k != skey:
                    if sup_k not in type_supers[skey]:
                        type_supers[skey].append(sup_k)
                    inherit_sites.add((skey, sup_k, sline, scol))
                    data.relationships.add(
                        RelRec("inherits", src_key=skey, dst_key=sup_k, site_path=path, site_line=sline, site_col=scol)
                    )
                    simple_len = len(sname.rsplit(".", 1)[-1])
                    data.occurrences.add(OccRec(sup_k, path, sline, scol, sline, scol + simple_len, "reference", skey))
        elif d["kind"] == "field" and parent_key and d.get("field_type"):
            ft_k = _resolve_type(d["field_type"], env, enclosing_keys)
            if ft_k:
                type_field_types[parent_key][d["name"]] = ft_k
        elif d["kind"] == "method" and parent_key and d.get("ret_type"):
            rt_k = _resolve_type(d["ret_type"], env, enclosing_keys)
            if rt_k:
                type_method_ret_types[parent_key][d["name"]] = rt_k
        elif d["kind"] == "function" and d.get("ret_type"):
            rt_k = _resolve_type(d["ret_type"], env, enclosing_keys)
            if rt_k:
                top_fn_ret_types[skey] = rt_k

    # Conformances added via `extension Type: Proto1, Proto2`
    for path, ext, target_key in resolved_extensions:
        if target_key is None:
            continue
        env = file_imports[path]
        for sname, sline, scol in ext.get("supers") or ():
            sup_k = _resolve_type(sname, env, [target_key])
            if sup_k and sup_k != target_key:
                if sup_k not in type_supers[target_key]:
                    type_supers[target_key].append(sup_k)
                inherit_sites.add((target_key, sup_k, sline, scol))
                data.relationships.add(
                    RelRec("inherits", src_key=target_key, dst_key=sup_k, site_path=path, site_line=sline, site_col=scol)
                )
                simple_len = len(sname.rsplit(".", 1)[-1])
                data.occurrences.add(OccRec(sup_k, path, sline, scol, sline, scol + simple_len, "reference", target_key))

    # Transitive XCTestCase subclass propagation
    changed = True
    while changed:
        changed = False
        for tkey, sups in type_supers.items():
            if tkey not in xctest_type_keys and any(s in xctest_type_keys for s in sups):
                xctest_type_keys.add(tkey)
                sym_test_scope.add(tkey)
                changed = True

    # Mark members of XCTestCase / @Suite types as test_scope and collect test_case entries
    for path, d, skey, parent_key, _ in registered_decls:
        if parent_key and (parent_key in xctest_type_keys or parent_key in suite_type_keys or parent_key in sym_test_scope):
            sym_test_scope.add(skey)
        attr_names = {a[0].rsplit(".", 1)[-1] for a in d.get("attrs") or ()}
        is_swift_testing = "Test" in attr_names and d["kind"] in ("function", "method")
        is_xctest_method = (
            parent_key in xctest_type_keys
            and d["kind"] == "method"
            and d["name"].startswith("test")
            and len(d.get("params") or ()) == 0
        )
        if is_swift_testing or is_xctest_method:
            sym_test_scope.add(skey)
            test_case_entries.append((path, d, skey, parent_key))

    # Emit test_scope facts
    for path, d, skey, _, _ in registered_decls:
        if skey in sym_test_scope:
            data.facts.append(FactRec("test_scope", "1", path=path, line=d["start"][0], symbol_key=skey, source=SOURCE_NAME))

    # Helper lookup functions for Pass 3b
    def _pick_overload(cands: list[tuple[int | None, str]], arity: int | None) -> str | None:
        if not cands:
            return None
        if arity is None:
            for ca, ck in cands:
                if ca is None:
                    return ck
            return cands[0][1]
        for ca, ck in cands:
            if ca == arity:
                return ck
        for ca, ck in cands:
            if ca is not None:
                return ck
        return cands[0][1]

    def _lookup_member(tkey: str, member: str, arity: int | None = None, _seen: set[str] | None = None) -> str | None:
        seen = _seen if _seen is not None else set()
        if tkey in seen:
            return None
        seen.add(tkey)
        cands = type_members.get(tkey, {}).get(member)
        if cands:
            return _pick_overload(cands, arity)
        for sup in type_supers.get(tkey, ()):
            hit = _lookup_member(sup, member, arity, seen)
            if hit:
                return hit
        return None

    def _lookup_field_type(tkey: str, field_name: str, _seen: set[str] | None = None) -> str | None:
        seen = _seen if _seen is not None else set()
        if tkey in seen:
            return None
        seen.add(tkey)
        hit = type_field_types.get(tkey, {}).get(field_name)
        if hit:
            return hit
        for sup in type_supers.get(tkey, ()):
            hit = _lookup_field_type(sup, field_name, seen)
            if hit:
                return hit
        return None

    def _lookup_method_ret_type(tkey: str, method_name: str, _seen: set[str] | None = None) -> str | None:
        seen = _seen if _seen is not None else set()
        if tkey in seen:
            return None
        seen.add(tkey)
        hit = type_method_ret_types.get(tkey, {}).get(method_name)
        if hit:
            return hit
        for sup in type_supers.get(tkey, ()):
            hit = _lookup_method_ret_type(sup, method_name, seen)
            if hit:
                return hit
        return None

    def _resolve_top_sym(name: str, env: dict, arity: int | None) -> str | None:
        if not name or name in SWIFT_BUILTINS:
            return None
        cur_mod = env["mod"]
        cur_path = env["path"]
        fp = file_private_syms.get(cur_path, {}).get(name)
        if fp:
            return fp
        cands = [
            (ca, ck)
            for ca, ck in mod_top_syms.get(cur_mod, {}).get(name, ())
            if _is_visible_from(ck, cur_mod, cur_mod, True, cur_path)
        ]
        if cands:
            return _pick_overload(cands, arity)
        if name in env["specific_imports"]:
            smod, ssub, stestable = env["specific_imports"][name]
            scands = [
                (ca, ck)
                for ca, ck in mod_top_syms.get(smod, {}).get(ssub.rsplit(".", 1)[-1], ())
                if _is_visible_from(ck, cur_mod, smod, stestable, cur_path)
            ]
            if scands:
                return _pick_overload(scands, arity)
        for imod, itestable in env["imported_mods"].items():
            icands = [
                (ca, ck)
                for ca, ck in mod_top_syms.get(imod, {}).get(name, ())
                if _is_visible_from(ck, cur_mod, imod, itestable, cur_path)
            ]
            if icands:
                return _pick_overload(icands, arity)
        return None

    fn_prod_callees: dict[str, set[str]] = defaultdict(set)

    def _emit_ref(src_key: str, dst_key: str, rel_kind: str, path: str, tok: Tok) -> None:
        if not dst_key or dst_key == src_key:
            return
        data.relationships.add(
            RelRec(rel_kind, src_key=src_key, dst_key=dst_key, site_path=path, site_line=tok.line, site_col=tok.col)
        )
        data.occurrences.add(OccRec(dst_key, path, tok.line, tok.col, tok.end_line, tok.end_col, "reference", src_key))
        if rel_kind == "calls" and dst_key not in sym_test_scope:
            fn_prod_callees[src_key].add(dst_key)

    # Extension `where`-clause type references
    for path, ext, target_key in resolved_extensions:
        if target_key is None:
            continue
        env = file_imports[path]
        code = parsed_files[path]["code"]
        s_lo, s_hi = ext["sig_range"]
        k = s_lo
        while k < s_hi:
            if code[k].kind == "IDENT":
                qname, k_next, last_tok = _read_qualified_name(code, k, s_hi)
                if last_tok is not None:
                    dst_k = _resolve_type(qname, env, [target_key])
                    if dst_k and dst_k != target_key and (target_key, dst_k, last_tok.line, last_tok.col) not in inherit_sites:
                        _emit_ref(target_key, dst_k, "uses", path, last_tok)
                k = k_next
                continue
            k += 1

    # Pass 3b: Attributes, signature type refs, function/method bodies, statements
    for path, d, skey, parent_key, enclosing_keys in registered_decls:
        env = file_imports[path]
        code = parsed_files[path]["code"]
        cur_type = enclosing_keys[-1] if enclosing_keys else parent_key
        gen_params = d.get("gen_params") or set()

        # Attribute / property-wrapper / macro references `@MyWrapper`
        for aname, al, ac in d.get("anno_refs") or ():
            akey = _resolve_type(aname, env, enclosing_keys) or _resolve_top_sym(aname, env, None)
            if akey and akey != skey:
                simple_len = len(aname.rsplit(".", 1)[-1])
                data.relationships.add(RelRec("uses", src_key=skey, dst_key=akey, site_path=path, site_line=al, site_col=ac))
                data.occurrences.add(OccRec(akey, path, al, ac, al, ac + simple_len, "reference", skey))

        # Signature type references -> `uses`
        sr = d.get("sig_range")
        if sr:
            s_lo, s_hi = sr
            k = s_lo
            while k < s_hi:
                tk = code[k]
                if tk.kind == "IDENT" and tk.val not in gen_params and tk.val not in SWIFT_BUILTINS:
                    # Skip parameter labels (`label: Type` where next token is `:`)
                    if k + 1 < s_hi and code[k + 1].kind == "OP" and code[k + 1].val == ":":
                        # Unless inside a generic constraint `<T: Proto>` or `: Proto` — label is preceded by `(` or `,` or another IDENT
                        prev_v = code[k - 1].val if k > s_lo and code[k - 1].kind == "OP" else ""
                        if prev_v in ("(", ",") or (k > s_lo and code[k - 1].kind == "IDENT"):
                            k += 1
                            continue
                    qname, k_next, last_tok = _read_qualified_name(code, k, s_hi)
                    if last_tok is not None and (last_tok.line, last_tok.col) != d["name_pos"]:
                        dst_k = _resolve_type(qname, env, enclosing_keys)
                        if dst_k and dst_k != skey and (skey, dst_k, last_tok.line, last_tok.col) not in inherit_sites:
                            _emit_ref(skey, dst_k, "uses", path, last_tok)
                    k = k_next
                    continue
                k += 1

        # Function / method / constructor / destructor / computed-property body analysis
        br = d.get("body_range")
        if not br:
            continue
        b_lo, b_hi = br

        if d["kind"] in ("function", "method", "constructor", "destructor"):
            stmts = _extract_statements(code, b_lo, b_hi)
            if stmts:
                data.statements[(path, skey)] = stmts

        # Build parameter + local variable type map
        var_types: dict[str, str] = {}
        local_names: set[str] = set()
        for pname, ptype in d.get("params") or ():
            if pname:
                local_names.add(pname)
                if ptype:
                    pt_k = _resolve_type(ptype, env, enclosing_keys)
                    if pt_k:
                        var_types[pname] = pt_k

        def _resolve_rhs_value_type(
            _code: list[Tok],
            lo: int,
            hi: int,
            cur_vars: dict[str, str],
            _env=env,
            _ek=enclosing_keys,
            _ct=cur_type,
        ) -> str | None:
            jj = lo
            while jj < hi and (
                (_code[jj].kind == "KW" and _code[jj].val == "try")
                or (_code[jj].kind == "IDENT" and _code[jj].val == "await")
                or (_code[jj].kind == "OP" and _code[jj].val in ("?", "!"))
            ):
                jj += 1
            if jj >= hi:
                return None
            # `self.prop` or `self.method()`
            if _code[jj].kind == "KW" and _code[jj].val == "self" and _ct:
                if jj + 2 < hi and _code[jj + 1].kind == "OP" and _code[jj + 1].val == "." and _code[jj + 2].kind == "IDENT":
                    mname = _code[jj + 2].val
                    is_c, _ = _is_swift_call_after(_code, jj + 2, hi)
                    return _lookup_method_ret_type(_ct, mname) if is_c else _lookup_field_type(_ct, mname)
                return _ct
            if _code[jj].kind == "IDENT":
                # `varName.prop` or `varName.method()`
                if jj + 2 < hi and _code[jj + 1].kind == "OP" and _code[jj + 1].val == "." and _code[jj + 2].kind == "IDENT":
                    base_t = cur_vars.get(_code[jj].val) or _resolve_type(_code[jj].val, _env, _ek)
                    if base_t:
                        mname = _code[jj + 2].val
                        is_c, _ = _is_swift_call_after(_code, jj + 2, hi)
                        return _lookup_method_ret_type(base_t, mname) if is_c else _lookup_field_type(base_t, mname)
                # `factory()`
                is_c, _ = _is_swift_call_after(_code, jj, hi)
                if is_c:
                    fn_k = _resolve_top_sym(_code[jj].val, _env, None)
                    if fn_k and fn_k in top_fn_ret_types:
                        return top_fn_ret_types[fn_k]
                    if _ct:
                        return _lookup_method_ret_type(_ct, _code[jj].val)
                elif _code[jj].val in cur_vars:
                    return cur_vars[_code[jj].val]
            return None

        local_vt, decl_locals = _collect_local_var_types(
            code,
            b_lo,
            b_hi,
            lambda tn, _e=env, _ek=enclosing_keys: _resolve_type(tn, _e, _ek),
            _resolve_rhs_value_type,
        )
        local_names.update(decl_locals)
        for vn, vtk in local_vt.items():
            var_types.setdefault(vn, vtk)

        # Scan body tokens for calls and references
        k = b_lo + 1
        while k < b_hi:
            tk = code[k]

            # Dotted chain starting with `self.x`, `Self.x`, `super.x`, or `ident.x` (supporting `?.` / `!.`)
            if (
                (tk.kind == "IDENT" or (tk.kind == "KW" and tk.val in ("self", "Self", "super")))
                and k + 2 < b_hi
            ):
                # Check for `.` or `?.` or `!.`
                dot_idx = k + 1
                if code[dot_idx].kind == "OP" and code[dot_idx].val in ("?", "!") and dot_idx + 1 < b_hi:
                    dot_idx += 1
                if (
                    code[dot_idx].kind == "OP"
                    and code[dot_idx].val == "."
                    and dot_idx + 1 < b_hi
                    and (code[dot_idx + 1].kind == "IDENT" or (code[dot_idx + 1].kind == "KW" and code[dot_idx + 1].val == "init"))
                ):
                    prev_op = code[k - 1].val if k > b_lo and code[k - 1].kind == "OP" else ""
                    if prev_op != ".":
                        # Collect dotted segments: [(tok, is_call, arity, after_idx)]
                        segs: list[Tok] = [tk]
                        m = dot_idx
                        while m + 1 < b_hi:
                            if code[m].kind == "OP" and code[m].val in ("?", "!") and m + 1 < b_hi:
                                m += 1
                            if (
                                code[m].kind == "OP"
                                and code[m].val == "."
                                and m + 1 < b_hi
                                and (code[m + 1].kind == "IDENT" or (code[m + 1].kind == "KW" and code[m + 1].val == "init"))
                            ):
                                segs.append(code[m + 1])
                                m += 2
                                continue
                            break

                        # Determine initial receiver type or module
                        recv_t: str | None = None
                        start_seg = 1
                        last_is_call, last_paren = _is_swift_call_after(code, m - 1, b_hi)
                        last_arity = _count_call_args(code, last_paren, b_hi) if last_paren is not None else None

                        if tk.kind == "KW" and tk.val in ("self", "Self"):
                            recv_t = cur_type
                        elif tk.kind == "KW" and tk.val == "super" and cur_type:
                            rhs = segs[1]
                            is_c1 = len(segs) == 2 and last_is_call
                            ar1 = last_arity if is_c1 else None
                            for sup in type_supers.get(cur_type, ()):
                                dst_k = _lookup_member(sup, rhs.val, ar1)
                                if dst_k:
                                    _emit_ref(skey, dst_k, "calls" if is_c1 else "uses", path, rhs)
                                    recv_t = _lookup_method_ret_type(sup, rhs.val) if is_c1 else _lookup_field_type(sup, rhs.val)
                                    break
                            start_seg = 2
                        elif tk.val in env["imported_mods"] or tk.val == env["mod"]:
                            # Module-qualified: `Mod.Sym` or `Mod.Type.member`
                            tmod = tk.val
                            testable = True if tmod == env["mod"] else env["imported_mods"][tmod]
                            seg1 = segs[1]
                            t_hit = mod_types.get(tmod, {}).get(seg1.val)
                            if t_hit and _is_visible_from(t_hit, env["mod"], tmod, testable, path):
                                if len(segs) == 2 and last_is_call:
                                    ctor_k = _pick_overload(type_ctors.get(t_hit, []), last_arity)
                                    _emit_ref(skey, ctor_k or t_hit, "calls" if ctor_k else "uses", path, seg1)
                                    if ctor_k:
                                        data.relationships.add(
                                            RelRec("uses", src_key=skey, dst_key=t_hit, site_path=path, site_line=seg1.line, site_col=seg1.col)
                                        )
                                else:
                                    _emit_ref(skey, t_hit, "uses", path, seg1)
                                recv_t = t_hit
                                start_seg = 2
                            else:
                                is_c1 = len(segs) == 2 and last_is_call
                                ar1 = last_arity if is_c1 else None
                                mcands = [
                                    (ca, ck)
                                    for ca, ck in mod_top_syms.get(tmod, {}).get(seg1.val, ())
                                    if _is_visible_from(ck, env["mod"], tmod, testable, path)
                                ]
                                dst_k = _pick_overload(mcands, ar1)
                                if dst_k:
                                    _emit_ref(skey, dst_k, "calls" if is_c1 else "uses", path, seg1)
                                start_seg = 2
                        else:
                            # Local variable, field of `self`, or type name
                            if tk.val in var_types:
                                recv_t = var_types[tk.val]
                            else:
                                t_hit = _resolve_type(tk.val, env, enclosing_keys)
                                if t_hit:
                                    recv_t = t_hit
                                    _emit_ref(skey, t_hit, "uses", path, tk)
                                elif cur_type and tk.val not in local_names:
                                    recv_t = _lookup_field_type(cur_type, tk.val)
                                    fld_k = _lookup_member(cur_type, tk.val, None)
                                    if fld_k:
                                        _emit_ref(skey, fld_k, "uses", path, tk)

                        # Walk remaining segments in the dotted chain
                        for si in range(start_seg, len(segs)):
                            if not recv_t:
                                break
                            seg = segs[si]
                            is_last = si == len(segs) - 1
                            is_c = is_last and last_is_call
                            ar = last_arity if is_c else None
                            nested_k = type_nested.get(recv_t, {}).get(seg.val)
                            if nested_k and not is_c:
                                _emit_ref(skey, nested_k, "uses", path, seg)
                                recv_t = nested_k
                                continue
                            if nested_k and is_c:
                                ctor_k = _pick_overload(type_ctors.get(nested_k, []), ar)
                                _emit_ref(skey, ctor_k or nested_k, "calls" if ctor_k else "uses", path, seg)
                                recv_t = nested_k
                                continue
                            dst_k = _lookup_member(recv_t, seg.val, ar)
                            if dst_k:
                                _emit_ref(skey, dst_k, "calls" if is_c else "uses", path, seg)
                            recv_t = _lookup_method_ret_type(recv_t, seg.val) if is_c else _lookup_field_type(recv_t, seg.val)

                        k = m
                        continue

            # Unqualified identifier call or reference
            if tk.kind == "IDENT" and tk.val not in SWIFT_BUILTINS and tk.val not in gen_params:
                prev_op = code[k - 1].val if k > b_lo and code[k - 1].kind == "OP" else ""
                # Skip member access RHS (`.foo`) and argument labels (`foo(label: val)`)
                is_arg_label = (
                    k + 1 < b_hi
                    and code[k + 1].kind == "OP"
                    and code[k + 1].val == ":"
                    and prev_op in ("(", ",")
                )
                if prev_op != "." and not is_arg_label:
                    is_c, open_p = _is_swift_call_after(code, k, b_hi)
                    ar = _count_call_args(code, open_p, b_hi) if open_p is not None else None
                    dst_k = None
                    rel_kind = "calls" if is_c else "uses"

                    if is_c:
                        # 1. Type initializer call `MyType(...)`
                        t_hit = _resolve_type(tk.val, env, enclosing_keys)
                        if t_hit:
                            ctor_k = _pick_overload(type_ctors.get(t_hit, []), ar)
                            if ctor_k:
                                _emit_ref(skey, ctor_k, "calls", path, tk)
                                data.relationships.add(
                                    RelRec("uses", src_key=skey, dst_key=t_hit, site_path=path, site_line=tk.line, site_col=tk.col)
                                )
                                k += 1
                                continue
                            _emit_ref(skey, t_hit, "uses", path, tk)
                            k += 1
                            continue
                        # 2. Implicit `self` method call
                        for ek in reversed(enclosing_keys):
                            dst_k = _lookup_member(ek, tk.val, ar)
                            if dst_k:
                                break
                        # 3. Module / imported top-level function
                        if not dst_k:
                            dst_k = _resolve_top_sym(tk.val, env, ar)
                    else:
                        if tk.val not in local_names:
                            dst_k = _resolve_type(tk.val, env, enclosing_keys)
                            if not dst_k and cur_type:
                                dst_k = _lookup_member(cur_type, tk.val, None)
                            if not dst_k:
                                dst_k = _resolve_top_sym(tk.val, env, None)

                    if dst_k:
                        _emit_ref(skey, dst_k, rel_kind, path, tk)

            k += 1

    # Emit test_case facts with collected production callees
    for path, d, skey, parent_key in test_case_entries:
        attr_map = {a[0].rsplit(".", 1)[-1]: a[3] for a in d.get("attrs") or ()}
        parent_rec = data.symbols.get(parent_key) if parent_key else None
        if "Test" in attr_map:
            macro = "@Test"
            custom = attr_map["Test"]
            case_name = custom or (f"{parent_rec.name}.{d['name']}" if parent_rec else d["name"])
            tags = [parent_rec.name] if parent_rec else []
        else:
            macro = "XCTest"
            case_name = f"{parent_rec.name}.{d['name']}" if parent_rec else d["name"]
            tags = [parent_rec.name] if parent_rec else []
        payload = {
            "name": case_name,
            "end_line": d["end"][0],
            "macro": macro,
            "tags": tags,
            "callees": sorted(fn_prod_callees.get(skey, ())),
        }
        data.facts.append(
            FactRec(
                "test_case",
                json.dumps(payload),
                path=path,
                line=d["start"][0],
                symbol_key=skey,
                source=SOURCE_NAME,
            )
        )

    log(f"swift: {len(data.paths)} files, {len(data.symbols)} symbols, {len(data.relationships)} relationships")
    return data
