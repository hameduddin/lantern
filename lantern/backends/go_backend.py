"""Pure-stdlib Go indexer backend for Lantern.

Parses Go source files (.go) with a Go lexer (handling raw backtick strings, rune literals,
comments, and Go 1.18+ generic type parameters), resolves intra-module imports via `go.mod`
(including `replace` directives), extracts structs, interfaces, type aliases, functions,
methods (linked to receiver types), struct fields, top-level vars/consts, call/use/embed
relationships, occurrences, external_use facts, and function body statements.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass

from lantern.model import FactRec, IndexData, OccRec, RelRec, SymbolRec

GO_KEYWORDS = frozenset({
    "break", "case", "chan", "const", "continue", "default", "defer", "else",
    "fallthrough", "for", "func", "go", "goto", "if", "import", "interface",
    "map", "package", "range", "return", "select", "struct", "switch", "type", "var",
})

GO_BUILTINS = frozenset({
    "append", "cap", "clear", "close", "complex", "copy", "delete", "imag", "len",
    "make", "max", "min", "new", "panic", "print", "println", "real", "recover",
    "any", "bool", "byte", "comparable", "complex64", "complex128", "error",
    "float32", "float64", "int", "int8", "int16", "int32", "int64", "rune",
    "string", "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
    "true", "false", "iota", "nil",
})

_CONT_OPS = frozenset({
    "+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>", "&^", "&&", "||",
    "==", "!=", "<", "<=", ">", ">=", "=", ":=", ",", "<-",
})


@dataclass(frozen=True)
class Tok:
    kind: str   # IDENT, KW, STR, NUM, OP, COMMENT
    val: str
    line: int
    col: int
    end_line: int
    end_col: int


def tokenize_go(text: str) -> list[Tok]:
    """Lex Go source text into 1-based line/col tokens (including comments for doc attachment)."""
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

        # Line comment //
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

        # Block comment /* ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            start_l, start_c = line, col
            j = text.find("*/", i + 2)
            j = n if j == -1 else j + 2
            val = text[i:j]
            nl = val.count("\n")
            if nl:
                end_l = line + nl
                end_c = len(val.rsplit("\n", 1)[1]) + 1
            else:
                end_l = line
                end_c = col + len(val)
            toks.append(Tok("COMMENT", val, start_l, start_c, end_l, end_c))
            line, col = end_l, end_c
            i = j
            continue

        # Raw string `...`
        if ch == "`":
            start_l, start_c = line, col
            j = text.find("`", i + 1)
            j = n if j == -1 else j + 1
            val = text[i:j]
            nl = val.count("\n")
            if nl:
                end_l = line + nl
                end_c = len(val.rsplit("\n", 1)[1]) + 1
            else:
                end_l = line
                end_c = col + len(val)
            toks.append(Tok("STR", val, start_l, start_c, end_l, end_c))
            line, col = end_l, end_c
            i = j
            continue

        # Interpreted string "..." or rune '...'
        if ch in ('"', "'"):
            quote = ch
            start_l, start_c = line, col
            j = i + 1
            while j < n:
                c2 = text[j]
                if c2 == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c2 == quote:
                    j += 1
                    break
                if c2 == "\n":
                    break
                j += 1
            val = text[i:j]
            toks.append(Tok("STR", val, start_l, start_c, line, col + len(val)))
            col += len(val)
            i = j
            continue

        # Identifier / Keyword
        if ch.isalpha() or ch == "_":
            start_c = col
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            val = text[i:j]
            kind = "KW" if val in GO_KEYWORDS else "IDENT"
            toks.append(Tok(kind, val, line, start_c, line, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Number
        if ch.isdigit():
            start_c = col
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "._"):
                j += 1
            val = text[i:j]
            toks.append(Tok("NUM", val, line, start_c, line, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Two/three-char operators
        start_c = col
        if text[i:i + 3] in ("...", "<<=", ">>=", "&^="):
            val = text[i:i + 3]
        elif text[i:i + 2] in (
            ":=", "<-", "==", "!=", "<=", ">=", "&&", "||", "++", "--",
            "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<", ">>", "&^",
        ):
            val = text[i:i + 2]
        else:
            val = ch
        toks.append(Tok("OP", val, line, start_c, line, start_c + len(val)))
        col += len(val)
        i += len(val)

    return toks


def _parse_go_mods(repo: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return `(mods, local_replaces)`:
    - `mods`: [(dir_rel, module_path)] longest dir prefix first
    - `local_replaces`: [(old_mod_path, target_dir_rel)] for local `replace old => ./local` rules.
    """
    mods: list[tuple[str, str]] = []
    replaces: list[tuple[str, str]] = []
    skip = {".git", ".lantern", "vendor", "node_modules", "third_party"}
    repo_real = os.path.realpath(repo)
    for cur, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
        if "go.mod" not in files:
            continue
        rel_dir = os.path.relpath(cur, repo).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        try:
            with open(os.path.join(cur, "go.mod"), encoding="utf-8", errors="replace") as f:
                in_rep_block = False
                for raw_ln in f:
                    ln = raw_ln.split("//", 1)[0].strip()
                    if not ln:
                        continue
                    m = re.match(r"^module\s+(\S+)", ln)
                    if m:
                        mods.append((rel_dir, m.group(1).strip('"')))
                        continue
                    if re.match(r"^replace\s*\(", ln):
                        in_rep_block = True
                        continue
                    if in_rep_block:
                        if ln.startswith(")"):
                            in_rep_block = False
                            continue
                        rep_line = ln
                    elif ln.startswith("replace "):
                        rep_line = ln[len("replace "):].strip()
                    else:
                        continue
                    mr = re.match(r'^(\S+)(?:\s+\S+)?\s*=>\s*(\S+)', rep_line)
                    if mr:
                        old_mod = mr.group(1).strip('"')
                        new_tgt = mr.group(2).strip('"')
                        if new_tgt.startswith((".", "/")):
                            abs_tgt = os.path.realpath(os.path.join(cur, new_tgt))
                            if abs_tgt == repo_real or abs_tgt.startswith(repo_real + os.sep):
                                t_rel = os.path.relpath(abs_tgt, repo_real).replace(os.sep, "/")
                                replaces.append((old_mod, "" if t_rel == "." else t_rel))
        except OSError:
            pass
    mods.sort(key=lambda x: len(x[0]), reverse=True)
    replaces.sort(key=lambda x: len(x[0]), reverse=True)
    return mods, replaces


def _find_matching(code: list[Tok], idx: int, open_ch: str, close_ch: str) -> int:
    """Return index of matching closing delimiter for `code[idx]`, or `len(code) - 1`."""
    depth = 0
    n = len(code)
    j = idx
    while j < n:
        if code[j].kind == "OP":
            if code[j].val == open_ch:
                depth += 1
            elif code[j].val == close_ch:
                depth -= 1
                if depth == 0:
                    return j
        j += 1
    return n - 1


def _doc_before(comments_by_end_line: dict[int, list[Tok]], start_line: int) -> str | None:
    """Collect contiguous // or /* */ doc comments ending immediately above start_line."""
    lines_out: list[str] = []
    cur = start_line - 1
    while cur >= 1 and cur in comments_by_end_line:
        chunk = comments_by_end_line[cur]
        for t in reversed(chunk):
            raw = t.val
            if raw.startswith("//"):
                lines_out.append(raw[2:].strip())
            elif raw.startswith("/*") and raw.endswith("*/"):
                inner = [ln.strip().lstrip("*").strip() for ln in raw[2:-2].splitlines()]
                lines_out.extend(reversed([x for x in inner if x]))
            cur = t.line - 1
    if not lines_out:
        return None
    lines_out.reverse()
    return "\n".join(lines_out).strip() or None


def _sig_text(lines: list[str], start_line: int, end_line: int, stop_before_brace: bool = True) -> str:
    chunk = "\n".join(lines[max(0, start_line - 1):min(len(lines), end_line)])
    if stop_before_brace:
        # Strip only the final body-opening '{' at the end of the signature, preserving `interface{}` / `struct{}`
        chunk = re.sub(r"\s*\{\s*$", "", chunk)
    return " ".join(chunk.split()).strip()[:240]


def _extract_statements(code: list[Tok], body_start: int, body_end: int) -> list[list]:
    """Extract structured control/call statements inside a Go function body `{ ... }`."""
    stmts: list[list] = []
    n = min(body_end, len(code) - 1)
    i = body_start + 1

    def _emit(sl: int, el: int, kind: str, parent: int | None, parts: dict) -> int:
        idx = len(stmts)
        stmts.append([sl, el, kind, parent, parts])
        return idx

    def _find_ctrl_body_brace(start_j: int, hi: int) -> int | None:
        """Find the block-opening `{` for `if`/`for`/`switch`/`select`, skipping `()`, `[]`,
        inline `struct{}`/`interface{}`, and composite literals like `[]int{1, 2}`."""
        j = start_j
        while j < hi:
            tok = code[j]
            if tok.kind == "OP" and tok.val == "(":
                j = _find_matching(code, j, "(", ")") + 1
                continue
            if tok.kind == "OP" and tok.val == "[":
                j = _find_matching(code, j, "[", "]") + 1
                continue
            if tok.kind == "OP" and tok.val == "{":
                # Check if this `{` is an inline struct/interface type or composite literal followed by another `{`
                end_b = _find_matching(code, j, "{", "}")
                prev = code[j - 1] if j > start_j else None
                if prev and prev.kind == "KW" and prev.val in ("struct", "interface"):
                    j = end_b + 1
                    continue
                # Composite literal like `for _, v := range []int{1, 2} {` -> next token on same line is `{` or op/comma
                nxt = code[end_b + 1] if end_b + 1 < hi else None
                if nxt and nxt.line == code[end_b].end_line and nxt.kind == "OP" and nxt.val in ("{", ".", ",", ";", "+", "-", "==", "!=", "&&", "||"):
                    j = end_b + 1
                    continue
                return j
            j += 1
        return None

    def _walk_block(lo: int, hi: int, parent: int | None) -> None:
        k = lo
        while k < hi:
            t = code[k]
            if t.kind == "KW" and t.val in ("if", "for", "switch", "select"):
                kw = t.val
                sl = t.line
                brace_idx = _find_ctrl_body_brace(k + 1, hi)
                if brace_idx is not None:
                    end_b = _find_matching(code, brace_idx, "{", "}")
                    hdr = " ".join(x.val for x in code[k + 1:brace_idx])[:120]
                    sid = _emit(sl, code[end_b].end_line, kw, parent, {"cond": hdr} if hdr else {})
                    _walk_block(brace_idx + 1, min(end_b, hi), sid)
                    k = end_b + 1
                    continue
                k += 1
                continue
            if t.kind == "KW" and t.val in ("return", "defer", "go"):
                kw = t.val
                sl = t.line
                j = k + 1
                while j < hi:
                    if code[j].kind == "OP" and code[j].val == ";":
                        break
                    if code[j].kind == "OP" and code[j].val == "(":
                        j = _find_matching(code, j, "(", ")") + 1
                        continue
                    if code[j].kind == "OP" and code[j].val == "{":
                        j = _find_matching(code, j, "{", "}") + 1
                        continue
                    if code[j].line > sl:
                        break
                    j += 1
                el = code[max(k, j - 1)].end_line
                txt = " ".join(x.val for x in code[k + 1:j])[:120]
                _emit(sl, el, kw, parent, {"expr": txt} if txt else {})
                k = max(k + 1, j)
                continue
            if t.kind == "IDENT":
                # Regular call `fn(...)` or generic call `fn[T](...)`
                call_p = None
                if k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "(":
                    call_p = k + 1
                elif k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "[":
                    end_br = _find_matching(code, k + 1, "[", "]")
                    if end_br + 1 < hi and code[end_br + 1].kind == "OP" and code[end_br + 1].val == "(":
                        call_p = end_br + 1
                if call_p is not None:
                    end_p = _find_matching(code, call_p, "(", ")")
                    callee = t.val
                    if k >= 2 and code[k - 1].kind == "OP" and code[k - 1].val == "." and code[k - 2].kind == "IDENT":
                        callee = code[k - 2].val + "." + callee
                    _emit(t.line, code[end_p].end_line, "call", parent, {"callee": callee})
                    k = end_p + 1
                    continue
            k += 1

    _walk_block(i, n, None)
    return stmts[:200]


def _extract_receiver(code: list[Tok], lo: int, hi: int) -> tuple[str, str]:
    """Parse `(r *Store[T])` or `(*Store[T])` into `(recv_var, recv_type)` ignoring `[...]` generics."""
    idents: list[str] = []
    j = lo
    while j < hi:
        if code[j].kind == "OP" and code[j].val == "[":
            j = _find_matching(code, j, "[", "]") + 1
            continue
        if code[j].kind == "IDENT":
            idents.append(code[j].val)
        j += 1
    if len(idents) >= 2:
        return idents[0], idents[1]
    if len(idents) == 1:
        return "", idents[0]
    return "", ""


def _parse_value_spec(
    code: list[Tok],
    start_idx: int,
    limit: int,
    lines: list[str],
    comments_by_end: dict[int, list[Tok]],
    decls: list[dict],
    doc_fallback: str | None = None,
) -> int:
    """Parse one Go ValueSpec (`a, b Type = expr` or `_ Interface = (*Impl)(nil)`), advancing past
    the entire spec (including balanced groups and multi-line binary operator continuations)."""
    if start_idx >= limit:
        return limit
    if code[start_idx].kind != "IDENT":
        return start_idx + 1

    # 1. Collect comma-separated LHS identifiers
    lhs_toks = [code[start_idx]]
    m = start_idx + 1
    while m + 1 < limit and code[m].kind == "OP" and code[m].val == "," and code[m + 1].kind == "IDENT":
        lhs_toks.append(code[m + 1])
        m += 2

    # 2. Scan the rest of the ValueSpec (type and/or `= expr`), tracking line continuations
    cur_line = lhs_toks[-1].end_line
    sig_start = m
    while m < limit:
        tok = code[m]
        if tok.kind == "OP" and tok.val == ";":
            m += 1
            break
        if tok.line > cur_line:
            prev = code[m - 1]
            # Continue onto next line only if previous token was a continuation operator
            if not (prev.kind == "OP" and prev.val in _CONT_OPS):
                break
        if tok.kind == "OP" and tok.val == "{":
            m = _find_matching(code, m, "{", "}")
            cur_line = code[m].end_line
            m += 1
            continue
        if tok.kind == "OP" and tok.val == "(":
            m = _find_matching(code, m, "(", ")")
            cur_line = code[m].end_line
            m += 1
            continue
        if tok.kind == "OP" and tok.val == "[":
            m = _find_matching(code, m, "[", "]")
            cur_line = code[m].end_line
            m += 1
            continue
        cur_line = tok.end_line
        m += 1

    end_tok = code[max(start_idx, m - 1)]
    spec_doc = _doc_before(comments_by_end, lhs_toks[0].line) or doc_fallback
    sig = _sig_text(lines, lhs_toks[0].line, end_tok.end_line, stop_before_brace=False)[:140]
    for nt in lhs_toks:
        if nt.val == "_":
            continue
        decls.append({
            "kind": "variable",
            "name": nt.val,
            "recv_type": "",
            "recv_var": "",
            "start": (nt.line, nt.col),
            "end": (end_tok.end_line, end_tok.end_col),
            "name_pos": (nt.line, nt.col),
            "is_def": True,
            "sig": sig,
            "doc": spec_doc,
            "body_range": None,
            "sig_range": (sig_start, m),
        })
    return m


def _parse_go_file(path: str, text: str) -> dict:
    """Parse one Go file into package metadata, imports, declarations, and body token ranges."""
    all_toks = tokenize_go(text)
    comments_by_end: dict[int, list[Tok]] = defaultdict(list)
    code: list[Tok] = []
    for t in all_toks:
        if t.kind == "COMMENT":
            comments_by_end[t.end_line].append(t)
        else:
            code.append(t)

    lines = text.splitlines()
    pkg_name = ""
    imports: list[tuple[str, str, int]] = []  # (explicit_alias_or_empty, import_path, line)
    decls: list[dict] = []

    n = len(code)
    i = 0
    while i < n:
        t = code[i]

        # package <name>
        if t.kind == "KW" and t.val == "package" and i + 1 < n and code[i + 1].kind == "IDENT":
            pkg_name = code[i + 1].val
            i += 2
            continue

        # import ...
        if t.kind == "KW" and t.val == "import":
            i += 1
            if i < n and code[i].kind == "OP" and code[i].val == "(":
                end_p = _find_matching(code, i, "(", ")")
                j = i + 1
                while j < end_p:
                    alias = ""
                    if (code[j].kind == "OP" and code[j].val in (".", "_")) or (
                        code[j].kind == "IDENT" and j + 1 < end_p and code[j + 1].kind == "STR"
                    ):
                        alias = code[j].val
                        j += 1
                    if j < end_p and code[j].kind == "STR":
                        imp = code[j].val.strip('"`')
                        imports.append((alias, imp, code[j].line))
                    j += 1
                i = end_p + 1
            else:
                alias = ""
                if i < n and (
                    (code[i].kind == "OP" and code[i].val in (".", "_"))
                    or (code[i].kind == "IDENT" and i + 1 < n and code[i + 1].kind == "STR")
                ):
                    alias = code[i].val
                    i += 1
                if i < n and code[i].kind == "STR":
                    imp = code[i].val.strip('"`')
                    imports.append((alias, imp, code[i].line))
                    i += 1
            continue

        # type ...
        if t.kind == "KW" and t.val == "type":
            doc_top = _doc_before(comments_by_end, t.line)
            i += 1
            if i < n and code[i].kind == "OP" and code[i].val == "(":
                end_p = _find_matching(code, i, "(", ")")
                j = i + 1
                while j < end_p:
                    j = _parse_type_spec(code, j, end_p, lines, comments_by_end, decls, fallback_doc=None)
                i = end_p + 1
            else:
                i = _parse_type_spec(code, i, n, lines, comments_by_end, decls, fallback_doc=doc_top)
            continue

        # func [ (recv) ] Name [T ...] (params) [ret] { body }
        if t.kind == "KW" and t.val == "func":
            start_tok = t
            doc = _doc_before(comments_by_end, t.line)
            j = i + 1
            recv_var = ""
            recv_type = ""
            if j < n and code[j].kind == "OP" and code[j].val == "(":
                end_r = _find_matching(code, j, "(", ")")
                recv_var, recv_type = _extract_receiver(code, j + 1, end_r)
                j = end_r + 1
            if j < n and code[j].kind == "IDENT":
                name_tok = code[j]
                j += 1
                # Optional generic type parameters [...]
                if j < n and code[j].kind == "OP" and code[j].val == "[":
                    j = _find_matching(code, j, "[", "]") + 1
                # Parameter list (...)
                if j < n and code[j].kind == "OP" and code[j].val == "(":
                    j = _find_matching(code, j, "(", ")") + 1
                # Scan return type until body `{` or next top-level decl on a new line
                body_start = None
                body_end = None
                sig_end_line = code[max(i, j - 1)].end_line
                while j < n:
                    tk = code[j]
                    # A new top-level decl keyword starting on a fresh line ends a bodyless (extern/asm) func decl
                    if tk.kind == "KW" and tk.val in ("func", "type", "var", "const", "import") and tk.line > sig_end_line:
                        prev = code[j - 1]
                        if not (prev.kind == "OP" and prev.val in ("(", ",", "<-", "chan")):
                            break
                    # Inline `struct { ... }` or `interface { ... }` in return type is NOT the function body!
                    if (
                        tk.kind == "KW"
                        and tk.val in ("struct", "interface")
                        and j + 1 < n
                        and code[j + 1].kind == "OP"
                        and code[j + 1].val == "{"
                    ):
                        end_t = _find_matching(code, j + 1, "{", "}")
                        sig_end_line = code[end_t].end_line
                        j = end_t + 1
                        continue
                    # Function return type `func(...) ...` on same signature line: skip its param list
                    if tk.kind == "KW" and tk.val == "func":
                        sig_end_line = tk.end_line
                        j += 1
                        if j < n and code[j].kind == "OP" and code[j].val == "(":
                            end_fp = _find_matching(code, j, "(", ")")
                            sig_end_line = code[end_fp].end_line
                            j = end_fp + 1
                        continue
                    if tk.kind == "OP" and tk.val == "{":
                        body_start = j
                        body_end = _find_matching(code, j, "{", "}")
                        sig_end_line = tk.line
                        break
                    if tk.kind == "OP" and tk.val == "(":
                        end_rp = _find_matching(code, j, "(", ")")
                        sig_end_line = code[end_rp].end_line
                        j = end_rp + 1
                        continue
                    if tk.kind == "OP" and tk.val == "[":
                        end_rb = _find_matching(code, j, "[", "]")
                        sig_end_line = code[end_rb].end_line
                        j = end_rb + 1
                        continue
                    sig_end_line = tk.end_line
                    j += 1
                end_tok = code[body_end] if body_end is not None else code[max(i, j - 1)]
                decls.append({
                    "kind": "method" if recv_type else "function",
                    "name": name_tok.val,
                    "recv_type": recv_type,
                    "recv_var": recv_var,
                    "start": (start_tok.line, start_tok.col),
                    "end": (end_tok.end_line, end_tok.end_col),
                    "name_pos": (name_tok.line, name_tok.col),
                    "is_def": body_start is not None,
                    "sig": _sig_text(lines, start_tok.line, sig_end_line, stop_before_brace=(body_start is not None)),
                    "doc": doc,
                    "body_range": (body_start, body_end) if body_start is not None and body_end is not None else None,
                    "sig_range": (i + 1, body_start if body_start is not None else j),
                })
                i = (body_end + 1) if body_end is not None else j
                continue

        # Top-level const / var declarations
        if t.kind == "KW" and t.val in ("const", "var"):
            doc_top = _doc_before(comments_by_end, t.line)
            j = i + 1
            if j < n and code[j].kind == "OP" and code[j].val == "(":
                end_p = _find_matching(code, j, "(", ")")
                k = j + 1
                while k < end_p:
                    k = _parse_value_spec(code, k, end_p, lines, comments_by_end, decls, doc_fallback=None)
                i = end_p + 1
                continue
            i = _parse_value_spec(code, j, n, lines, comments_by_end, decls, doc_fallback=doc_top)
            continue

        # Skip stray blocks
        if t.kind == "OP" and t.val == "{":
            i = _find_matching(code, i, "{", "}") + 1
            continue
        i += 1

    return {
        "path": path,
        "pkg": pkg_name,
        "imports": imports,
        "decls": decls,
        "code": code,
        "lines": lines,
    }


def _parse_type_spec(
    code: list[Tok],
    idx: int,
    limit: int,
    lines: list[str],
    comments_by_end: dict[int, list[Tok]],
    decls: list[dict],
    fallback_doc: str | None,
) -> int:
    if idx >= limit or code[idx].kind != "IDENT":
        return idx + 1
    nt = code[idx]
    doc = _doc_before(comments_by_end, nt.line) or fallback_doc
    j = idx + 1
    # Optional generic type parameters [T any]
    if j < limit and code[j].kind == "OP" and code[j].val == "[":
        j = _find_matching(code, j, "[", "]") + 1
    is_alias = False
    if j < limit and code[j].kind == "OP" and code[j].val == "=":
        is_alias = True
        j += 1

    if j < limit and code[j].kind == "KW" and code[j].val in ("struct", "interface"):
        tkind = code[j].val
        b_start = j + 1
        while b_start < limit and not (code[b_start].kind == "OP" and code[b_start].val == "{"):
            b_start += 1
        if b_start < limit:
            b_end = _find_matching(code, b_start, "{", "}")
            members, embeds = _parse_type_members(code, b_start + 1, b_end, tkind, lines, comments_by_end)
            decls.append({
                "kind": tkind,
                "name": nt.val,
                "recv_type": "",
                "recv_var": "",
                "start": (nt.line, nt.col),
                "end": (code[b_end].end_line, code[b_end].end_col),
                "name_pos": (nt.line, nt.col),
                "is_def": True,
                "sig": f"type {nt.val} {tkind}",
                "doc": doc,
                "members": members,
                "embeds": embeds,
                "body_range": None,
                "sig_range": (b_start + 1, b_end),
            })
            return b_end + 1

    # Named type or type alias (handles multi-line `type Fn func(\n a int,\n) error`)
    cur_line = code[max(idx, j - 1)].end_line
    m = j
    while m < limit:
        tok = code[m]
        if tok.kind == "OP" and tok.val == ";":
            m += 1
            break
        if tok.line > cur_line:
            prev = code[m - 1]
            if not (prev.kind == "OP" and prev.val in _CONT_OPS):
                break
        if tok.kind == "OP" and tok.val == "{":
            m = _find_matching(code, m, "{", "}")
            cur_line = code[m].end_line
            m += 1
            continue
        if tok.kind == "OP" and tok.val == "(":
            m = _find_matching(code, m, "(", ")")
            cur_line = code[m].end_line
            m += 1
            continue
        if tok.kind == "OP" and tok.val == "[":
            m = _find_matching(code, m, "[", "]")
            cur_line = code[m].end_line
            m += 1
            continue
        cur_line = tok.end_line
        m += 1
    end_tok = code[max(idx, m - 1)]
    decls.append({
        "kind": "type_alias" if is_alias else "typedef",
        "name": nt.val,
        "recv_type": "",
        "recv_var": "",
        "start": (nt.line, nt.col),
        "end": (end_tok.end_line, end_tok.end_col),
        "name_pos": (nt.line, nt.col),
        "is_def": True,
        "sig": _sig_text(lines, nt.line, end_tok.end_line, stop_before_brace=False)[:180],
        "doc": doc,
        "members": [],
        "embeds": [],
        "body_range": None,
        "sig_range": (j, m),
    })
    return m


def _match_embed_tokens(toks: list[Tok]) -> tuple[str, str, int] | None:
    """If `toks` (tags already removed) is an embedded type (`[*] [pkg.] Type [T...]`),
    return `(pkg_alias, type_name, line)`, else None."""
    if not toks:
        return None
    j = 0
    if toks[j].kind == "OP" and toks[j].val == "*":
        j += 1
    if j >= len(toks) or toks[j].kind != "IDENT":
        return None
    pkg_alias = ""
    if j + 2 < len(toks) and toks[j + 1].kind == "OP" and toks[j + 1].val == "." and toks[j + 2].kind == "IDENT":
        pkg_alias = toks[j].val
        type_tok = toks[j + 2]
        rest = toks[j + 3:]
    else:
        type_tok = toks[j]
        rest = toks[j + 1:]
    # Only trailing generic args `[...]` are allowed for an embed
    if not rest:
        return pkg_alias, type_tok.val, type_tok.line
    if rest[0].kind == "OP" and rest[0].val == "[" and rest[-1].kind == "OP" and rest[-1].val == "]":
        return pkg_alias, type_tok.val, type_tok.line
    return None


def _parse_type_members(
    code: list[Tok],
    lo: int,
    hi: int,
    tkind: str,
    lines: list[str],
    comments_by_end: dict[int, list[Tok]],
) -> tuple[list[dict], list[tuple[str, str, int]]]:
    """Parse fields/embeds of a struct or method specs/embeds of an interface."""
    members: list[dict] = []
    embeds: list[tuple[str, str, int]] = []  # (pkg_alias, type_name, line)
    k = lo
    while k < hi:
        cur_line = code[k].line
        line_toks: list[Tok] = []
        end_tok = code[k]
        while k < hi and code[k].line <= cur_line:
            tk = code[k]
            if tk.kind == "OP" and tk.val == ";":
                k += 1
                break
            if tk.kind == "OP" and tk.val in ("{", "(", "["):
                close_ch = {"{": "}", "(": ")", "[": "]"}[tk.val]
                end_g = _find_matching(code, k, tk.val, close_ch)
                line_toks.append(tk)
                if end_g > k:
                    line_toks.append(code[end_g])
                end_tok = code[end_g]
                cur_line = end_tok.end_line
                k = end_g + 1
                continue
            line_toks.append(tk)
            end_tok = tk
            cur_line = tk.end_line
            k += 1
        if not line_toks:
            continue
        first = line_toks[0]
        if tkind == "interface":
            # Method spec: Foo(a int) error
            if first.kind == "IDENT" and len(line_toks) >= 2 and line_toks[1].kind == "OP" and line_toks[1].val == "(":
                members.append({
                    "kind": "method",
                    "name": first.val,
                    "start": (first.line, first.col),
                    "end": (end_tok.end_line, end_tok.end_col),
                    "name_pos": (first.line, first.col),
                    "is_def": False,
                    "sig": _sig_text(lines, first.line, end_tok.end_line, stop_before_brace=False)[:180],
                    "doc": _doc_before(comments_by_end, first.line),
                })
            else:
                emb = _match_embed_tokens(line_toks)
                if emb:
                    embeds.append(emb)
        else:
            # Strip trailing struct tag string literal if present
            non_tag = line_toks[:-1] if line_toks[-1].kind == "STR" else line_toks
            if not non_tag:
                continue
            emb = _match_embed_tokens(non_tag)
            if emb:
                embeds.append(emb)
            elif non_tag[0].kind == "IDENT":
                # Named field(s): a, b Type
                f_names = [non_tag[0]]
                m_idx = 1
                while m_idx + 1 < len(non_tag) and non_tag[m_idx].val == "," and non_tag[m_idx + 1].kind == "IDENT":
                    f_names.append(non_tag[m_idx + 1])
                    m_idx += 2
                for fn in f_names:
                    if fn.val == "_":
                        continue
                    members.append({
                        "kind": "field",
                        "name": fn.val,
                        "start": (fn.line, fn.col),
                        "end": (end_tok.end_line, end_tok.end_col),
                        "name_pos": (fn.line, fn.col),
                        "is_def": True,
                        "sig": _sig_text(lines, fn.line, end_tok.end_line, stop_before_brace=False)[:140],
                        "doc": _doc_before(comments_by_end, fn.line),
                    })
    return members, embeds


def _is_call_after(code: list[Tok], idx: int, limit: int) -> bool:
    """True when `code[idx]` is followed by `(...)` or generic `[...](...)`."""
    nxt = idx + 1
    if nxt >= limit or code[nxt].kind != "OP":
        return False
    if code[nxt].val == "(":
        return True
    if code[nxt].val == "[":
        end_b = _find_matching(code, nxt, "[", "]")
        return end_b + 1 < limit and code[end_b + 1].kind == "OP" and code[end_b + 1].val == "("
    return False


def run(repo: str, cfg, files: list[str], log=print) -> IndexData:
    """Index Go files in `repo` and return an IndexData instance."""
    data = IndexData(indexer="go-stdlib")
    if not files:
        return data

    mods, local_replaces = _parse_go_mods(repo)

    def _dir_of(p: str) -> str:
        return os.path.dirname(p).replace(os.sep, "/")

    def _import_path_for_dir(rel_dir: str) -> str:
        for mod_dir, mod_path in mods:
            if not mod_dir:
                return f"{mod_path}/{rel_dir}" if rel_dir else mod_path
            if rel_dir == mod_dir:
                return mod_path
            if rel_dir.startswith(mod_dir + "/"):
                return f"{mod_path}/{rel_dir[len(mod_dir) + 1:]}"
        return rel_dir or "."

    # Pass 1: parse every .go file
    parsed_files: dict[str, dict] = {}
    pkg_dir_files: dict[str, list[str]] = defaultdict(list)
    pkg_dir_main_pkg: dict[str, str] = {}  # pdir -> non-test declared package name
    import_to_dir: dict[str, str] = {}

    for p in files:
        full = os.path.join(repo, p)
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            data.warnings.append(f"{p}: could not read ({e})")
            continue
        data.paths.add(p)
        pf = _parse_go_file(p, text)
        parsed_files[p] = pf
        pdir = _dir_of(p)
        pkg_dir_files[pdir].append(p)
        if pf["pkg"] and not pf["pkg"].endswith("_test") and pdir not in pkg_dir_main_pkg:
            pkg_dir_main_pkg[pdir] = pf["pkg"]
        imp_path = _import_path_for_dir(pdir)
        import_to_dir[imp_path] = pdir

    # Register local `replace old_mod => ./local_dir` import aliases
    for old_mod, tgt_dir in local_replaces:
        for pdir in pkg_dir_files:
            if not tgt_dir:
                imp = f"{old_mod}/{pdir}" if pdir else old_mod
                import_to_dir.setdefault(imp, pdir)
            elif pdir == tgt_dir:
                import_to_dir.setdefault(old_mod, pdir)
            elif pdir.startswith(tgt_dir + "/"):
                imp = f"{old_mod}/{pdir[len(tgt_dir) + 1:]}"
                import_to_dir.setdefault(imp, pdir)

    # Pass 2: register symbols keyed by `(pdir, pkg)` so `package foo_test` never collides with `package foo`
    pkg_syms: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    pkg_methods: dict[tuple[str, str], dict[tuple[str, str], str]] = defaultdict(dict)
    file_decl_keys: dict[str, list[tuple[dict, str]]] = defaultdict(list)

    for p in sorted(parsed_files):
        pf = parsed_files[p]
        pdir = _dir_of(p)
        pkg = pf["pkg"] or os.path.basename(pdir) or "main"
        scope = (pdir, pkg)
        key_prefix = f"go:{pdir}:{pkg}:" if pdir else f"go::{pkg}:"
        q_prefix = f"{pkg}."

        for d in pf["decls"]:
            if d["kind"] == "method":
                continue
            name = d["name"]
            # Go allows multiple `func init()` definitions in the same package
            if d["kind"] == "function" and name == "init":
                key = f"{key_prefix}init@{p}:{d['start'][0]}"
            else:
                key = key_prefix + name
            qname = q_prefix + name
            rec = SymbolRec(
                key=key,
                name=name,
                qualified_name=qname,
                kind=d["kind"],
                path=p,
                start=d["start"],
                end=d["end"],
                name_pos=d["name_pos"],
                is_definition=d["is_def"],
                display_name=d["sig"],
                signature=d["sig"],
                documentation=d["doc"],
            )
            data.add_symbol(rec)
            if name != "init":
                pkg_syms[scope][name] = key
            file_decl_keys[p].append((d, key))
            nl, nc = d["name_pos"]
            data.occurrences.add(OccRec(key, p, nl, nc, nl, nc + len(name), "definition" if d["is_def"] else "declaration"))

            for m in d.get("members") or []:
                mkey = f"{key}.{m['name']}"
                mqname = f"{qname}.{m['name']}"
                mrec = SymbolRec(
                    key=mkey,
                    name=m["name"],
                    qualified_name=mqname,
                    kind=m["kind"],
                    path=p,
                    start=m["start"],
                    end=m["end"],
                    name_pos=m["name_pos"],
                    is_definition=m["is_def"],
                    parent_key=key,
                    display_name=m["sig"],
                    signature=m["sig"],
                    documentation=m["doc"],
                )
                data.add_symbol(mrec)
                if m["kind"] == "method":
                    pkg_methods[scope][(name, m["name"])] = mkey
                mnl, mnc = m["name_pos"]
                data.occurrences.add(OccRec(mkey, p, mnl, mnc, mnl, mnc + len(m["name"]), "definition" if m["is_def"] else "declaration", key))

    # Register receiver methods (linking parent_key to their receiver type in the same package)
    for p in sorted(parsed_files):
        pf = parsed_files[p]
        pdir = _dir_of(p)
        pkg = pf["pkg"] or os.path.basename(pdir) or "main"
        scope = (pdir, pkg)
        key_prefix = f"go:{pdir}:{pkg}:" if pdir else f"go::{pkg}:"
        for d in pf["decls"]:
            if d["kind"] != "method":
                continue
            rt = d["recv_type"]
            name = d["name"]
            parent_key = pkg_syms[scope].get(rt)
            key = f"{key_prefix}{rt}.{name}"
            qname = f"{pkg}.{rt}.{name}"
            rec = SymbolRec(
                key=key,
                name=name,
                qualified_name=qname,
                kind="method",
                path=p,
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
            pkg_methods[scope][(rt, name)] = key
            file_decl_keys[p].append((d, key))
            nl, nc = d["name_pos"]
            data.occurrences.add(OccRec(key, p, nl, nc, nl, nc + len(name), "definition" if d["is_def"] else "declaration", parent_key))

    # Primary non-test file per package directory for `includes` edges
    pkg_primary: dict[str, str] = {}
    for pdir, flist in pkg_dir_files.items():
        non_test = [x for x in flist if not x.endswith("_test.go")]
        pkg_primary[pdir] = min(non_test) if non_test else min(flist)

    # Pass 3: imports (`includes` + `external_use`), embeds (`inherits`), calls/uses, and statements
    for p in sorted(parsed_files):
        pf = parsed_files[p]
        pdir = _dir_of(p)
        pkg = pf["pkg"] or os.path.basename(pdir) or "main"
        cur_scope = (pdir, pkg)
        code = pf["code"]

        alias_to_scope: dict[str, tuple[str, str]] = {}
        dot_scopes: list[tuple[str, str]] = []
        for raw_alias, imp_path, imp_line in pf["imports"]:
            target_dir = import_to_dir.get(imp_path)
            if target_dir is not None:
                tgt_pkg = pkg_dir_main_pkg.get(target_dir) or os.path.basename(target_dir) or imp_path.rsplit("/", 1)[-1]
                tgt_scope = (target_dir, tgt_pkg)
                if raw_alias == ".":
                    dot_scopes.append(tgt_scope)
                elif raw_alias != "_":
                    eff_alias = raw_alias or tgt_pkg
                    alias_to_scope[eff_alias] = tgt_scope
                dst_file = pkg_primary.get(target_dir)
                if dst_file and dst_file != p:
                    data.relationships.add(RelRec("includes", src_path=p, dst_path=dst_file, site_path=p, site_line=imp_line))
            else:
                data.facts.append(FactRec("external_use", imp_path, path=p, line=imp_line, source="go-stdlib"))

        def _resolve_sym(
            pkg_alias: str,
            name: str,
            my_scope: tuple[str, str] = cur_scope,
            my_map: dict[str, tuple[str, str]] = alias_to_scope,
            my_dots: list[tuple[str, str]] = dot_scopes,
        ) -> str | None:
            if pkg_alias:
                ts = my_map.get(pkg_alias)
                return pkg_syms[ts].get(name) if ts is not None else None
            hit = pkg_syms[my_scope].get(name)
            if hit:
                return hit
            for ds in my_dots:
                dh = pkg_syms[ds].get(name)
                if dh:
                    return dh
            return None

        for d, skey in file_decl_keys[p]:
            # Embedded structs/interfaces -> inherits
            for epkg, ename, eline in d.get("embeds") or []:
                dst_k = _resolve_sym(epkg, ename)
                if dst_k and dst_k != skey:
                    data.relationships.add(RelRec("inherits", src_key=skey, dst_key=dst_k, site_path=p, site_line=eline))

            # Signature type references -> uses
            sr = d.get("sig_range")
            if sr:
                s_lo, s_hi = sr
                k = s_lo
                while k < s_hi:
                    tk = code[k]
                    if tk.kind == "IDENT" and tk.val not in GO_BUILTINS:
                        if k + 2 < s_hi and code[k + 1].val == "." and code[k + 2].kind == "IDENT" and tk.val in alias_to_scope:
                            dst_k = _resolve_sym(tk.val, code[k + 2].val)
                            if dst_k and dst_k != skey:
                                data.relationships.add(RelRec("uses", src_key=skey, dst_key=dst_k, site_path=p, site_line=code[k + 2].line, site_col=code[k + 2].col))
                                data.occurrences.add(OccRec(dst_k, p, code[k + 2].line, code[k + 2].col, code[k + 2].end_line, code[k + 2].end_col, "reference", skey))
                            k += 3
                            continue
                        dst_k = _resolve_sym("", tk.val)
                        if dst_k and dst_k != skey:
                            data.relationships.add(RelRec("uses", src_key=skey, dst_key=dst_k, site_path=p, site_line=tk.line, site_col=tk.col))
                            data.occurrences.add(OccRec(dst_k, p, tk.line, tk.col, tk.end_line, tk.end_col, "reference", skey))
                    k += 1

            # Function/method body calls, uses, and statements
            br = d.get("body_range")
            if not br:
                continue
            b_lo, b_hi = br
            stmts = _extract_statements(code, b_lo, b_hi)
            if stmts:
                data.statements[(p, skey)] = stmts

            recv_var = d.get("recv_var") or ""
            recv_type = d.get("recv_type") or ""
            k = b_lo + 1
            while k < b_hi:
                tk = code[k]
                if tk.kind == "IDENT" and tk.val not in GO_BUILTINS:
                    # Qualified call or reference: alias.Ident or recv.Method
                    if k + 2 < b_hi and code[k + 1].val == "." and code[k + 2].kind == "IDENT":
                        lhs, rhs = tk.val, code[k + 2]
                        is_call = _is_call_after(code, k + 2, b_hi)
                        dst_k = None
                        if recv_var and lhs == recv_var and recv_type:
                            dst_k = pkg_methods[cur_scope].get((recv_type, rhs.val))
                        elif lhs in alias_to_scope:
                            dst_k = _resolve_sym(lhs, rhs.val)
                        if dst_k and dst_k != skey:
                            data.relationships.add(
                                RelRec("calls" if is_call else "uses", src_key=skey, dst_key=dst_k, site_path=p, site_line=rhs.line, site_col=rhs.col)
                            )
                            data.occurrences.add(OccRec(dst_k, p, rhs.line, rhs.col, rhs.end_line, rhs.end_col, "reference", skey))
                        k += 3
                        continue

                    # Unqualified same-package (or dot-imported) call or type reference
                    prev_dot = k > b_lo and code[k - 1].kind == "OP" and code[k - 1].val == "."
                    if not prev_dot:
                        dst_k = _resolve_sym("", tk.val)
                        if dst_k and dst_k != skey:
                            is_call = _is_call_after(code, k, b_hi)
                            data.relationships.add(
                                RelRec("calls" if is_call else "uses", src_key=skey, dst_key=dst_k, site_path=p, site_line=tk.line, site_col=tk.col)
                            )
                            data.occurrences.add(OccRec(dst_k, p, tk.line, tk.col, tk.end_line, tk.end_col, "reference", skey))
                k += 1

    log(f"go: {len(data.paths)} files, {len(data.symbols)} symbols, {len(data.relationships)} relationships")
    return data
