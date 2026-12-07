"""Pure-stdlib Java indexer backend for Lantern.

Parses Java source files (.java) with a Java lexer (handling // and /* */ comments,
Javadoc /** ... */ doc attachment, Java 15+ text blocks \"\"\"...\"\"\", char/string literals,
annotations, and nested generics), resolves package and import relationships (single-type,
wildcard, and static imports), extracts classes, interfaces, annotation types (@interface),
enums, Java 16+ records, nested types, constructors, methods (with overload disambiguation),
fields, enum constants, extends/implements inheritance, lightweight field/param/local/var type
resolution for chained calls and method references, occurrences, external_use facts, and
method body statements.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass

from lantern.model import FactRec, IndexData, OccRec, RelRec, SymbolRec

JAVA_KEYWORDS = frozenset({
    "abstract", "assert", "boolean", "break", "byte", "case", "catch", "char",
    "class", "const", "continue", "default", "do", "double", "else", "enum",
    "extends", "final", "finally", "float", "for", "goto", "if", "implements",
    "import", "instanceof", "int", "interface", "long", "native", "new",
    "package", "private", "protected", "public", "return", "short", "static",
    "strictfp", "super", "switch", "synchronized", "this", "throw", "throws",
    "transient", "try", "void", "volatile", "while", "true", "false", "null",
})

JAVA_MODIFIERS = frozenset({
    "public", "protected", "private", "static", "final", "abstract", "strictfp",
    "native", "synchronized", "transient", "volatile", "default",
})

JAVA_PRIMITIVES = frozenset({
    "boolean", "byte", "char", "short", "int", "long", "float", "double", "void",
})

_NON_ANGLE_OPS = frozenset({
    ";", "{", "}", "==", "!=", "<=", ">=", "&&", "||", "=",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
    "+", "-", "*", "/", "%", "^", "|", "!", ":", "++", "--", "->", "::",
})


@dataclass(frozen=True)
class Tok:
    kind: str   # IDENT, KW, STR, NUM, OP, COMMENT
    val: str
    line: int
    col: int
    end_line: int
    end_col: int


def tokenize_java(text: str) -> list[Tok]:
    """Lex Java source text into 1-based line/col tokens (keeping comments for Javadoc)."""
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

        # Block / Javadoc comment /* ... */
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

        # Java 15+ text block """ ... """
        if ch == '"' and text[i:i + 3] == '"""':
            start_l, start_c = line, col
            j = i + 3
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j:j + 3] == '"""':
                    j += 3
                    break
                j += 1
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

        # Regular string "..." or char literal '...'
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

        # Identifier / Keyword ($ is valid in Java identifiers)
        if ch.isalpha() or ch in ("_", "$"):
            start_c = col
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in ("_", "$")):
                j += 1
            val = text[i:j]
            kind = "KW" if val in JAVA_KEYWORDS else "IDENT"
            toks.append(Tok(kind, val, line, start_c, line, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Number literal (supports underscores, hex/bin, decimal/hex floats, L/f/d suffixes)
        if ch.isdigit():
            start_c = col
            is_hex = text[i:i + 2] in ("0x", "0X")
            j = i + (2 if is_hex else 1)
            while j < n and (text[j].isalnum() or text[j] in "._"):
                c2 = text[j]
                if (
                    ((not is_hex and c2 in ("e", "E")) or (is_hex and c2 in ("p", "P")))
                    and j + 2 < n
                    and text[j + 1] in ("+", "-")
                    and text[j + 2].isdigit()
                ):
                    j += 2
                    continue
                j += 1
            val = text[i:j]
            toks.append(Tok("NUM", val, line, start_c, line, start_c + len(val)))
            col += j - i
            i = j
            continue

        # Operators (keep `<` and `>` as single tokens so nested generics `Map<String, List<T>>` match cleanly)
        start_c = col
        if text[i:i + 3] == "...":
            val = "..."
        elif text[i:i + 2] in (
            "::", "->", "==", "!=", "<=", ">=", "&&", "||", "++", "--",
            "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
        ):
            val = text[i:i + 2]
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


def _find_matching_angle(code: list[Tok], idx: int, limit: int) -> int | None:
    """Match a generic `<...>` argument/parameter list starting at `idx`.

    Returns the index of the closing `>`, or None if this `<` does not form a valid
    generic type list (e.g., comparison `a < b` or bit shift `a << b`).
    """
    if idx >= limit or not (code[idx].kind == "OP" and code[idx].val == "<"):
        return None
    depth = 0
    j = idx
    while j < limit:
        tk = code[j]
        if tk.kind in ("NUM", "STR"):
            return None
        if tk.kind == "KW" and tk.val not in ("extends", "super") and tk.val not in JAVA_PRIMITIVES:
            return None
        if tk.kind == "OP":
            if tk.val == "<":
                # Consecutive `<<` is a shift operator, never nested generics
                if j > idx and code[j - 1].kind == "OP" and code[j - 1].val == "<":
                    return None
                depth += 1
            elif tk.val == ">":
                depth -= 1
                if depth == 0:
                    return j
            elif tk.val in _NON_ANGLE_OPS:
                return None
            elif tk.val == "(":
                # Annotations inside type args: List<@Size(max=10) String>
                if j > idx and code[j - 1].kind == "IDENT":
                    j = _find_matching(code, j, "(", ")", limit)
                else:
                    return None
        j += 1
    return None


def _doc_before(comments_by_end_line: dict[int, list[Tok]], start_line: int) -> str | None:
    """Collect contiguous Javadoc /** */, /* */, or // comments ending directly above start_line."""
    lines_out: list[str] = []
    cur = start_line - 1
    while cur >= 1 and cur in comments_by_end_line:
        chunk = comments_by_end_line[cur]
        for t in reversed(chunk):
            raw = t.val
            if raw.startswith("//"):
                lines_out.append(raw[2:].lstrip("/").strip())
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


def _read_qualified_name(code: list[Tok], idx: int, limit: int) -> tuple[str, int, Tok | None]:
    """Read `a.b.C` starting at `idx`. Returns `(dotted_name, next_idx, last_tok)`."""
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


def _skip_annotations_only(
    code: list[Tok],
    idx: int,
    limit: int,
) -> tuple[int, list[tuple[str, int, int]]]:
    """Skip leading annotations (`@Foo`, `@pkg.Bar(...)`) without consuming `@interface`."""
    anno_refs: list[tuple[str, int, int]] = []
    j = idx
    while j < limit and code[j].kind == "OP" and code[j].val == "@":
        if j + 1 < limit and code[j + 1].kind == "KW" and code[j + 1].val == "interface":
            break
        j += 1
        qname, j2, last_tok = _read_qualified_name(code, j, limit)
        if qname and last_tok is not None:
            anno_refs.append((qname, last_tok.line, last_tok.col))
            j = j2
        if j < limit and code[j].kind == "OP" and code[j].val == "(":
            j = _find_matching(code, j, "(", ")", limit) + 1
    return j, anno_refs


def _skip_annotations_and_modifiers(
    code: list[Tok],
    idx: int,
    limit: int,
) -> tuple[int, list[str], int, list[tuple[str, int, int]]]:
    """Advance past annotations (`@Foo`, `@pkg.Bar(...)`) and Java modifiers (`public`, `static`, `sealed`, `non-sealed`, ...).

    Stops BEFORE `@interface` (which declares an annotation type).
    Returns `(new_idx, modifiers, first_line, annotation_refs)`.
    """
    mods: list[str] = []
    anno_refs: list[tuple[str, int, int]] = []
    first_line = code[idx].line if idx < limit else 1
    j = idx
    while j < limit:
        tk = code[j]
        # Annotation `@Name` or `@pkg.Name(...)` — but NOT `@interface`!
        if tk.kind == "OP" and tk.val == "@":
            if j + 1 < limit and code[j + 1].kind == "KW" and code[j + 1].val == "interface":
                break
            j, extra = _skip_annotations_only(code, j, limit)
            anno_refs.extend(extra)
            continue
        if tk.kind == "KW" and tk.val in JAVA_MODIFIERS:
            mods.append(tk.val)
            j += 1
            continue
        # Contextual modifier `sealed` (only when followed by another modifier or class/interface/record/@)
        if tk.kind == "IDENT" and tk.val == "sealed" and j + 1 < limit:
            nxt = code[j + 1]
            if (nxt.kind == "KW" and (nxt.val in JAVA_MODIFIERS or nxt.val in ("class", "interface"))) or (
                nxt.kind == "OP" and nxt.val == "@"
            ):
                mods.append("sealed")
                j += 1
                continue
        # Contextual modifier `non-sealed`
        if (
            tk.kind == "IDENT"
            and tk.val == "non"
            and j + 2 < limit
            and code[j + 1].kind == "OP"
            and code[j + 1].val == "-"
            and code[j + 2].kind == "IDENT"
            and code[j + 2].val == "sealed"
        ):
            mods.append("non-sealed")
            j += 3
            continue
        break
    return j, mods, first_line, anno_refs


def _parse_type_ref_list(code: list[Tok], idx: int, limit: int) -> tuple[list[tuple[str, int, int]], int]:
    """Parse comma-separated type references (`Foo<A, B>, pkg.Bar`) stopping at keyword/brace/semicolon.

    Returns `([(type_name, line, col), ...], next_idx)`.
    """
    refs: list[tuple[str, int, int]] = []
    j = idx
    while j < limit:
        tk = code[j]
        if tk.kind == "OP" and tk.val in ("{", ";"):
            break
        if tk.kind == "KW" and tk.val in ("extends", "implements", "throws"):
            break
        if tk.kind == "IDENT" and tk.val == "permits":
            break
        if tk.kind == "OP" and tk.val == "@":
            j, _ = _skip_annotations_only(code, j, limit)
            continue
        if tk.kind == "IDENT":
            qname, j2, last_tok = _read_qualified_name(code, j, limit)
            if qname and last_tok is not None:
                refs.append((qname, last_tok.line, last_tok.col))
            j = j2
            if j < limit and code[j].kind == "OP" and code[j].val == "<":
                end_a = _find_matching_angle(code, j, limit)
                if end_a is not None:
                    j = end_a + 1
            if j < limit and code[j].kind == "OP" and code[j].val == ",":
                j += 1
                continue
            continue
        j += 1
    return refs, j


def _parse_param_list(code: list[Tok], lo: int, hi: int) -> list[tuple[str, str, int, int]]:
    """Parse `(final List<User> users, Outer<String>.Inner inner, int count)` inside `code[lo:hi]`.

    Returns `[(param_type_simple_or_qname, param_name, name_line, name_col), ...]`.
    """
    params: list[tuple[str, str, int, int]] = []
    if lo >= hi:
        return params
    chunks: list[tuple[int, int]] = []
    seg_start = lo
    p_depth = b_depth = a_depth = 0
    j = lo
    while j < hi:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val == "(":
                p_depth += 1
            elif tk.val == ")":
                p_depth = max(0, p_depth - 1)
            elif tk.val == "[":
                b_depth += 1
            elif tk.val == "]":
                b_depth = max(0, b_depth - 1)
            elif tk.val == "<":
                a_depth += 1
            elif tk.val == ">":
                a_depth = max(0, a_depth - 1)
            elif tk.val == "," and p_depth == 0 and b_depth == 0 and a_depth == 0:
                chunks.append((seg_start, j))
                seg_start = j + 1
        j += 1
    chunks.append((seg_start, hi))

    for c_lo, c_hi in chunks:
        if c_lo >= c_hi:
            continue
        k, _, _, _ = _skip_annotations_and_modifiers(code, c_lo, c_hi)
        if k >= c_hi:
            continue
        tname = ""
        if code[k].kind == "KW" and code[k].val in JAVA_PRIMITIVES:
            tname = code[k].val
            k += 1
        elif code[k].kind == "IDENT":
            tname, k, _ = _read_qualified_name(code, k, c_hi)
        else:
            continue
        # Skip generic args, nested `.Inner<B>`, array dims, varargs, and type-use annotations
        while k < c_hi:
            tk = code[k]
            if tk.kind == "OP" and tk.val == "<":
                end_a = _find_matching_angle(code, k, c_hi)
                k = (end_a + 1) if end_a is not None else k + 1
                continue
            if tk.kind == "OP" and tk.val == "." and k + 1 < c_hi and code[k + 1].kind == "IDENT":
                sub, k, _ = _read_qualified_name(code, k + 1, c_hi)
                if sub:
                    tname = f"{tname}.{sub}" if tname else sub
                continue
            if tk.kind == "OP" and tk.val in ("[", "]", "..."):
                k += 1
                continue
            if tk.kind == "OP" and tk.val == "@":
                k, _ = _skip_annotations_only(code, k, c_hi)
                continue
            break
        if k < c_hi and code[k].kind == "IDENT":
            ptok = code[k]
            params.append((tname, ptok.val, ptok.line, ptok.col))
        elif tname:
            params.append((tname, "", code[c_lo].line, code[c_lo].col))
    return params


def _count_call_args(code: list[Tok], open_paren: int, limit: int) -> int:
    """Count top-level comma-separated arguments in `(...)` starting at `open_paren`."""
    end_p = _find_matching(code, open_paren, "(", ")", limit)
    if end_p <= open_paren + 1:
        return 0
    count = 1
    p_depth = b_depth = c_depth = a_depth = 0
    j = open_paren + 1
    while j < end_p:
        tk = code[j]
        if tk.kind == "OP":
            if tk.val == "(":
                p_depth += 1
            elif tk.val == ")":
                p_depth = max(0, p_depth - 1)
            elif tk.val == "[":
                b_depth += 1
            elif tk.val == "]":
                b_depth = max(0, b_depth - 1)
            elif tk.val == "{":
                c_depth += 1
            elif tk.val == "}":
                c_depth = max(0, c_depth - 1)
            elif tk.val == "<":
                prev = code[j - 1] if j > open_paren + 1 else None
                if (
                    prev is not None
                    and (prev.kind == "IDENT" or (prev.kind == "OP" and prev.val in (".", ")")))
                    and _find_matching_angle(code, j, end_p) is not None
                ):
                    a_depth += 1
            elif tk.val == ">" and a_depth > 0:
                a_depth -= 1
            elif tk.val == "," and p_depth == 0 and b_depth == 0 and c_depth == 0 and a_depth == 0:
                count += 1
        j += 1
    return count


def _extract_statements(code: list[Tok], body_start: int, body_end: int) -> list[list]:
    """Extract structured control/call statements inside a Java method or constructor `{ ... }`."""
    stmts: list[list] = []
    n = min(body_end, len(code) - 1)
    i = body_start + 1

    def _emit(sl: int, el: int, kind: str, parent: int | None, parts: dict) -> int:
        idx = len(stmts)
        stmts.append([sl, el, kind, parent, parts])
        return idx

    def _stmt_end_idx(start_k: int, hi: int) -> int:
        """Return token index ending a single statement starting at `start_k` (either `;` or
        the closing `}` of a nested block-bearing control statement like `if (b) { ... }`)."""
        if start_k < hi and code[start_k].kind == "KW" and code[start_k].val in (
            "if", "for", "while", "switch", "try", "do", "synchronized",
        ):
            j = start_k + 1
            if j < hi and code[j].kind == "OP" and code[j].val == "(":
                j = _find_matching(code, j, "(", ")", hi) + 1
            if j < hi and code[j].kind == "OP" and code[j].val == "{":
                return _find_matching(code, j, "{", "}", hi)
            if j < hi:
                return _stmt_end_idx(j, hi)
            return start_k
        j = start_k
        while j < hi:
            tk = code[j]
            if tk.kind == "OP":
                if tk.val == ";":
                    return j
                if tk.val == "(":
                    j = _find_matching(code, j, "(", ")", hi) + 1
                    continue
                if tk.val == "{":
                    j = _find_matching(code, j, "{", "}", hi) + 1
                    continue
                if tk.val == "[":
                    j = _find_matching(code, j, "[", "]", hi) + 1
                    continue
            j += 1
        return max(start_k, hi - 1)

    def _walk_block(lo: int, hi: int, parent: int | None) -> None:
        k = lo
        while k < hi:
            t = code[k]
            if t.kind == "KW" and t.val in ("if", "for", "while", "switch", "catch"):
                kw = t.val
                sl = t.line
                j = k + 1
                hdr = ""
                if j < hi and code[j].kind == "OP" and code[j].val == "(":
                    end_p = _find_matching(code, j, "(", ")", hi)
                    hdr = " ".join(x.val for x in code[j + 1:end_p])[:120]
                    j = end_p + 1
                if j < hi and code[j].kind == "OP" and code[j].val == "{":
                    end_b = _find_matching(code, j, "{", "}", hi)
                    sid = _emit(sl, code[end_b].end_line, kw, parent, {"cond": hdr} if hdr else {})
                    _walk_block(j + 1, min(end_b, hi), sid)
                    k = end_b + 1
                    continue
                if j < hi:
                    end_s = _stmt_end_idx(j, hi)
                    sid = _emit(sl, code[end_s].end_line, kw, parent, {"cond": hdr} if hdr else {})
                    _walk_block(j, min(end_s + 1, hi), sid)
                    k = end_s + 1
                    continue
                k += 1
                continue

            if t.kind == "KW" and t.val in ("try", "finally", "else", "do"):
                kw = t.val
                sl = t.line
                j = k + 1
                hdr = ""
                if kw == "try" and j < hi and code[j].kind == "OP" and code[j].val == "(":
                    end_p = _find_matching(code, j, "(", ")", hi)
                    hdr = " ".join(x.val for x in code[j + 1:end_p])[:120]
                    j = end_p + 1
                if kw == "else" and j < hi and code[j].kind == "KW" and code[j].val == "if":
                    k = j
                    continue
                if j < hi and code[j].kind == "OP" and code[j].val == "{":
                    end_b = _find_matching(code, j, "{", "}", hi)
                    end_l = code[end_b].end_line
                    next_k = end_b + 1
                    if kw == "do" and next_k < hi and code[next_k].kind == "KW" and code[next_k].val == "while":
                        w_p = next_k + 1
                        if w_p < hi and code[w_p].kind == "OP" and code[w_p].val == "(":
                            end_wp = _find_matching(code, w_p, "(", ")", hi)
                            hdr = " ".join(x.val for x in code[w_p + 1:end_wp])[:120]
                            end_l = code[end_wp].end_line
                            next_k = end_wp + 1
                            if next_k < hi and code[next_k].kind == "OP" and code[next_k].val == ";":
                                next_k += 1
                    sid = _emit(sl, end_l, kw, parent, {"cond": hdr} if hdr else {})
                    _walk_block(j + 1, min(end_b, hi), sid)
                    k = next_k
                    continue
                k += 1
                continue

            if t.kind == "KW" and t.val in ("return", "throw"):
                kw = t.val
                sl = t.line
                end_s = _stmt_end_idx(k + 1, hi)
                txt = " ".join(x.val for x in code[k + 1:end_s])[:120]
                _emit(sl, code[end_s].end_line, kw, parent, {"expr": txt} if txt else {})
                k = end_s + 1
                continue

            if t.kind == "IDENT" and k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "(":
                end_p = _find_matching(code, k + 1, "(", ")", hi)
                callee = t.val
                if k >= 2 and code[k - 1].kind == "OP" and code[k - 1].val == "." and code[k - 2].kind in ("IDENT", "KW"):
                    callee = code[k - 2].val + "." + callee
                _emit(t.line, code[end_p].end_line, "call", parent, {"callee": callee})
                k = end_p + 1
                continue

            k += 1

    _walk_block(i, n, None)
    return stmts[:200]


def _is_type_decl_at(code: list[Tok], idx: int, limit: int) -> tuple[str | None, int]:
    """Check if `code[idx]` starts a Java type declaration (`class`, `interface`, `enum`, `@interface`, contextual `record`)."""
    if idx >= limit:
        return None, idx
    tk = code[idx]
    if tk.kind == "KW" and tk.val in ("class", "interface", "enum") and idx + 1 < limit and code[idx + 1].kind == "IDENT":
        return tk.val, idx + 1
    if (
        tk.kind == "OP"
        and tk.val == "@"
        and idx + 2 < limit
        and code[idx + 1].kind == "KW"
        and code[idx + 1].val == "interface"
        and code[idx + 2].kind == "IDENT"
    ):
        return "annotation", idx + 2
    if tk.kind == "IDENT" and tk.val == "record" and idx + 1 < limit and code[idx + 1].kind == "IDENT":
        p = idx + 2
        if p < limit and code[p].kind == "OP" and code[p].val == "<":
            end_a = _find_matching_angle(code, p, limit)
            if end_a is not None:
                p = end_a + 1
        if p < limit and code[p].kind == "OP" and code[p].val == "(":
            return "record", idx + 1
    return None, idx


def _parse_type_decl(
    code: list[Tok],
    decl_start_idx: int,
    type_kw_idx: int,
    raw_kind: str,
    name_idx: int,
    limit: int,
    lines: list[str],
    comments_by_end: dict[int, list[Tok]],
    enclosing_names: list[str],
    decls: list[dict],
    anno_refs: list[tuple[str, int, int]],
) -> int:
    """Parse a top-level or nested class / interface / enum / record / @interface declaration."""
    start_tok = code[decl_start_idx]
    name_tok = code[name_idx]
    name = name_tok.val
    doc = _doc_before(comments_by_end, start_tok.line)

    j = name_idx + 1
    sig_start = name_idx
    if j < limit and code[j].kind == "OP" and code[j].val == "<":
        end_a = _find_matching_angle(code, j, limit)
        if end_a is not None:
            j = end_a + 1

    record_components: list[tuple[str, str, int, int]] = []
    if raw_kind == "record" and j < limit and code[j].kind == "OP" and code[j].val == "(":
        end_rp = _find_matching(code, j, "(", ")", limit)
        record_components = _parse_param_list(code, j + 1, end_rp)
        j = end_rp + 1

    supers: list[tuple[str, int, int]] = []
    while j < limit and not (code[j].kind == "OP" and code[j].val in ("{", ";")):
        tk = code[j]
        if tk.kind == "KW" and tk.val in ("extends", "implements"):
            refs, j = _parse_type_ref_list(code, j + 1, limit)
            supers.extend(refs)
            continue
        if tk.kind == "IDENT" and tk.val == "permits":
            _, j = _parse_type_ref_list(code, j + 1, limit)
            continue
        j += 1

    if j >= limit or not (code[j].kind == "OP" and code[j].val == "{"):
        return min(j + 1, limit)

    body_start = j
    body_end = _find_matching(code, body_start, "{", "}", limit)
    end_tok = code[body_end]

    sym_kind = {
        "class": "class",
        "record": "class",
        "interface": "interface",
        "annotation": "interface",
        "enum": "enum",
    }[raw_kind]

    type_path = enclosing_names + [name]
    decls.append({
        "kind": sym_kind,
        "raw_kind": raw_kind,
        "name": name,
        "type_path": type_path,
        "enclosing": list(enclosing_names),
        "start": (start_tok.line, start_tok.col),
        "end": (end_tok.end_line, end_tok.end_col),
        "name_pos": (name_tok.line, name_tok.col),
        "is_def": True,
        "sig": _sig_text(lines, start_tok.line, code[body_start].line, stop_before_brace=True),
        "doc": doc,
        "supers": supers,
        "anno_refs": anno_refs,
        "sig_range": (sig_start, body_start),
        "body_range": None,
        "params": [],
        "field_type": "",
        "record_arity": len(record_components),
    })

    for comp_type, comp_name, cl, cc in record_components:
        if not comp_name:
            continue
        decls.append({
            "kind": "field",
            "raw_kind": "record_component",
            "name": comp_name,
            "type_path": type_path + [comp_name],
            "enclosing": list(type_path),
            "start": (cl, cc),
            "end": (cl, cc + len(comp_name)),
            "name_pos": (cl, cc),
            "is_def": True,
            "sig": f"{comp_type} {comp_name}",
            "doc": None,
            "supers": [],
            "anno_refs": [],
            "sig_range": None,
            "body_range": None,
            "params": [],
            "field_type": comp_type,
        })

    _parse_type_body(
        code, body_start + 1, body_end, raw_kind, name, type_path, len(record_components),
        lines, comments_by_end, decls,
    )
    return body_end + 1


def _parse_type_body(
    code: list[Tok],
    lo: int,
    hi: int,
    raw_kind: str,
    simple_name: str,
    type_path: list[str],
    record_arity: int,
    lines: list[str],
    comments_by_end: dict[int, list[Tok]],
    decls: list[dict],
) -> None:
    """Parse members inside a Java class/interface/enum/record/`@interface` body."""
    k = lo

    # 1. Enum constants at start of an enum body (terminated by `;` or `}`)
    if raw_kind == "enum":
        while k < hi:
            if code[k].kind == "OP" and code[k].val == ";":
                k += 1
                break
            c_start = k
            k, _, _, c_annos = _skip_annotations_and_modifiers(code, k, hi)
            if k >= hi:
                break
            if code[k].kind == "OP" and code[k].val == ";":
                k += 1
                break
            if code[k].kind != "IDENT":
                break
            etok = code[k]
            k += 1
            if k < hi and code[k].kind == "OP" and code[k].val == "(":
                k = _find_matching(code, k, "(", ")", hi) + 1
            if k < hi and code[k].kind == "OP" and code[k].val == "{":
                k = _find_matching(code, k, "{", "}", hi) + 1
            end_tok = code[max(c_start, k - 1)]
            decls.append({
                "kind": "enumerator",
                "raw_kind": "enumerator",
                "name": etok.val,
                "type_path": type_path + [etok.val],
                "enclosing": list(type_path),
                "start": (code[c_start].line, code[c_start].col),
                "end": (end_tok.end_line, end_tok.end_col),
                "name_pos": (etok.line, etok.col),
                "is_def": True,
                "sig": _sig_text(lines, etok.line, etok.line, stop_before_brace=True)[:120],
                "doc": _doc_before(comments_by_end, code[c_start].line),
                "supers": [],
                "anno_refs": c_annos,
                "sig_range": None,
                "body_range": None,
                "params": [],
                "field_type": simple_name,
            })
            if k < hi and code[k].kind == "OP" and code[k].val == ",":
                k += 1
                continue
            if k < hi and code[k].kind == "OP" and code[k].val == ";":
                k += 1
                break
            break

    # 2. Regular members: nested types, initializer blocks, constructors, methods, fields
    while k < hi:
        if code[k].kind == "OP" and code[k].val == ";":
            k += 1
            continue

        decl_start = k
        k, _mods, _, anno_refs = _skip_annotations_and_modifiers(code, k, hi)
        if k >= hi:
            break

        # Instance or static initializer block: `[static] { ... }`
        if code[k].kind == "OP" and code[k].val == "{":
            k = _find_matching(code, k, "{", "}", hi) + 1
            continue

        # Nested type declaration
        nested_kind, name_idx = _is_type_decl_at(code, k, hi)
        if nested_kind is not None:
            k = _parse_type_decl(
                code, decl_start, k, nested_kind, name_idx, hi,
                lines, comments_by_end, type_path, decls, anno_refs,
            )
            continue

        # Optional method/constructor generic type parameters `<T extends Foo>`
        sig_start = k
        if code[k].kind == "OP" and code[k].val == "<":
            end_a = _find_matching_angle(code, k, hi)
            if end_a is not None:
                k = end_a + 1
            if k >= hi:
                break
            # Skip type-use annotations after `<T>` (e.g. `public <T> @Nullable T find(...)`)
            k, post_annos = _skip_annotations_only(code, k, hi)
            anno_refs.extend(post_annos)
            if k >= hi:
                break

        # Compact record constructor: `public Point { ... }`
        if (
            raw_kind == "record"
            and code[k].kind == "IDENT"
            and code[k].val == simple_name
            and k + 1 < hi
            and code[k + 1].kind == "OP"
            and code[k + 1].val == "{"
        ):
            ntok = code[k]
            b_start = k + 1
            b_end = _find_matching(code, b_start, "{", "}", hi)
            decls.append({
                "kind": "constructor",
                "raw_kind": "constructor",
                "name": simple_name,
                "type_path": type_path + [simple_name],
                "enclosing": list(type_path),
                "start": (code[decl_start].line, code[decl_start].col),
                "end": (code[b_end].end_line, code[b_end].end_col),
                "name_pos": (ntok.line, ntok.col),
                "is_def": True,
                "sig": _sig_text(lines, code[decl_start].line, code[b_start].line, stop_before_brace=True),
                "doc": _doc_before(comments_by_end, code[decl_start].line),
                "supers": [],
                "anno_refs": anno_refs,
                "sig_range": (sig_start, b_start),
                "body_range": (b_start, b_end),
                "params": [],
                "arity_override": record_arity,
                "field_type": "",
            })
            k = b_end + 1
            continue

        # Regular constructor: `ClassName ( params ) [throws ...] { ... }`
        if (
            code[k].kind == "IDENT"
            and code[k].val == simple_name
            and k + 1 < hi
            and code[k + 1].kind == "OP"
            and code[k + 1].val == "("
        ):
            ntok = code[k]
            end_p = _find_matching(code, k + 1, "(", ")", hi)
            params = _parse_param_list(code, k + 2, end_p)
            j = end_p + 1
            while j < hi and not (code[j].kind == "OP" and code[j].val in ("{", ";")):
                j += 1
            if j < hi and code[j].kind == "OP" and code[j].val == "{":
                b_end = _find_matching(code, j, "{", "}", hi)
                decls.append({
                    "kind": "constructor",
                    "raw_kind": "constructor",
                    "name": simple_name,
                    "type_path": type_path + [simple_name],
                    "enclosing": list(type_path),
                    "start": (code[decl_start].line, code[decl_start].col),
                    "end": (code[b_end].end_line, code[b_end].end_col),
                    "name_pos": (ntok.line, ntok.col),
                    "is_def": True,
                    "sig": _sig_text(lines, code[decl_start].line, code[j].line, stop_before_brace=True),
                    "doc": _doc_before(comments_by_end, code[decl_start].line),
                    "supers": [],
                    "anno_refs": anno_refs,
                    "sig_range": (sig_start, j),
                    "body_range": (j, b_end),
                    "params": params,
                    "field_type": "",
                })
                k = b_end + 1
                continue
            k = min(j + 1, hi)
            continue

        # Method (`ReturnType name(...)`) or field (`Type a [= ...], b;`)
        type_start = k
        base_type = ""
        if code[k].kind == "KW" and code[k].val in JAVA_PRIMITIVES:
            base_type = code[k].val
            k += 1
        elif code[k].kind == "IDENT":
            base_type, k, _ = _read_qualified_name(code, k, hi)
        else:
            k += 1
            continue

        while k < hi:
            tk = code[k]
            if tk.kind == "OP" and tk.val == "<":
                end_a = _find_matching_angle(code, k, hi)
                if end_a is not None:
                    k = end_a + 1
                    continue
                break
            if tk.kind == "OP" and tk.val == "." and k + 1 < hi and code[k + 1].kind == "IDENT":
                sub, k, _ = _read_qualified_name(code, k + 1, hi)
                if sub:
                    base_type = f"{base_type}.{sub}" if base_type else sub
                continue
            if tk.kind == "OP" and tk.val == "[" and k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "]":
                k += 2
                continue
            if tk.kind == "OP" and tk.val == "@":
                k, extra = _skip_annotations_only(code, k, hi)
                anno_refs.extend(extra)
                continue
            break

        if k >= hi or code[k].kind != "IDENT":
            while k < hi and not (code[k].kind == "OP" and code[k].val in (";", "{")):
                k += 1
            if k < hi and code[k].kind == "OP" and code[k].val == "{":
                k = _find_matching(code, k, "{", "}", hi) + 1
            elif k < hi:
                k += 1
            continue

        member_tok = code[k]

        # Method declaration
        if k + 1 < hi and code[k + 1].kind == "OP" and code[k + 1].val == "(":
            end_p = _find_matching(code, k + 1, "(", ")", hi)
            params = _parse_param_list(code, k + 2, end_p)
            j = end_p + 1
            while j < hi:
                tk = code[j]
                if tk.kind == "OP" and tk.val in ("{", ";"):
                    break
                if tk.kind == "KW" and tk.val == "default":
                    j += 1
                    while j < hi and not (code[j].kind == "OP" and code[j].val == ";"):
                        if code[j].kind == "OP" and code[j].val == "{":
                            j = _find_matching(code, j, "{", "}", hi) + 1
                            continue
                        if code[j].kind == "OP" and code[j].val == "(":
                            j = _find_matching(code, j, "(", ")", hi) + 1
                            continue
                        j += 1
                    break
                j += 1

            has_body = j < hi and code[j].kind == "OP" and code[j].val == "{"
            if has_body:
                b_end = _find_matching(code, j, "{", "}", hi)
                end_tok = code[b_end]
                sig_end_line = code[j].line
                body_range = (j, b_end)
                next_k = b_end + 1
            else:
                end_tok = code[min(j, hi - 1)]
                sig_end_line = end_tok.end_line
                body_range = None
                next_k = min(j + 1, hi)

            decls.append({
                "kind": "method",
                "raw_kind": "method",
                "name": member_tok.val,
                "type_path": type_path + [member_tok.val],
                "enclosing": list(type_path),
                "start": (code[decl_start].line, code[decl_start].col),
                "end": (end_tok.end_line, end_tok.end_col),
                "name_pos": (member_tok.line, member_tok.col),
                "is_def": has_body,
                "sig": _sig_text(lines, code[decl_start].line, sig_end_line, stop_before_brace=has_body),
                "doc": _doc_before(comments_by_end, code[decl_start].line),
                "supers": [],
                "anno_refs": anno_refs,
                "sig_range": (sig_start, j),
                "body_range": body_range,
                "params": params,
                "field_type": "",
            })
            k = next_k
            continue

        # Field declaration: `Type a [= init], b [= init];`
        field_toks: list[Tok] = [member_tok]
        j = k + 1
        seen_eq = False
        malformed_field = False
        while j < hi:
            tk = code[j]
            if tk.kind == "OP" and tk.val == ";":
                break
            if tk.kind == "OP" and tk.val == "=":
                seen_eq = True
                j += 1
                continue
            if tk.kind == "OP" and tk.val == "{":
                if not seen_eq:
                    # Unexpected block before any `=`: resync rather than swallowing rest of class
                    j = _find_matching(code, j, "{", "}", hi)
                    malformed_field = True
                    break
                j = _find_matching(code, j, "{", "}", hi) + 1
                continue
            if tk.kind == "OP" and tk.val == "(":
                j = _find_matching(code, j, "(", ")", hi) + 1
                continue
            if tk.kind == "OP" and tk.val == "[":
                j = _find_matching(code, j, "[", "]", hi) + 1
                continue
            if tk.kind == "OP" and tk.val == "<":
                end_a = _find_matching_angle(code, j, hi)
                if end_a is not None:
                    j = end_a + 1
                    continue
            if tk.kind == "OP" and tk.val == ",":
                seen_eq = False
                j += 1
                if j < hi and code[j].kind == "IDENT":
                    field_toks.append(code[j])
                    j += 1
                continue
            j += 1

        if malformed_field:
            k = min(j + 1, hi)
            continue

        end_tok = code[min(j, hi - 1)]
        doc = _doc_before(comments_by_end, code[decl_start].line)
        sig = _sig_text(lines, code[decl_start].line, end_tok.end_line, stop_before_brace=False)[:180]
        for ft in field_toks:
            decls.append({
                "kind": "field",
                "raw_kind": "field",
                "name": ft.val,
                "type_path": type_path + [ft.val],
                "enclosing": list(type_path),
                "start": (code[decl_start].line, code[decl_start].col),
                "end": (end_tok.end_line, end_tok.end_col),
                "name_pos": (ft.line, ft.col),
                "is_def": True,
                "sig": sig,
                "doc": doc,
                "supers": [],
                "anno_refs": anno_refs,
                "sig_range": (type_start, k),
                "body_range": None,
                "params": [],
                "field_type": base_type,
            })
        k = min(j + 1, hi)


def _parse_java_file(path: str, text: str) -> dict:
    """Parse one Java file into package, imports, and all top-level + nested declarations."""
    all_toks = tokenize_java(text)
    comments_by_end: dict[int, list[Tok]] = defaultdict(list)
    code: list[Tok] = []
    # Track lines that already contain a preceding code token so trailing inline comments
    # (`int x; // inline`) are not attached as doc comments to the next declaration.
    seen_code_lines: set[int] = set()
    for t in all_toks:
        if t.kind == "COMMENT":
            if t.line not in seen_code_lines:
                comments_by_end[t.end_line].append(t)
        else:
            code.append(t)
            seen_code_lines.add(t.line)
            seen_code_lines.add(t.end_line)

    lines = text.splitlines()
    pkg_name = ""
    imports: list[tuple[str, str, int]] = []
    decls: list[dict] = []

    n = len(code)
    i = 0
    while i < n:
        t = code[i]
        if t.kind == "OP" and t.val == ";":
            i += 1
            continue

        if t.kind == "KW" and t.val == "package":
            qname, j, _ = _read_qualified_name(code, i + 1, n)
            pkg_name = qname
            while j < n and not (code[j].kind == "OP" and code[j].val == ";"):
                j += 1
            i = min(j + 1, n)
            continue

        if t.kind == "KW" and t.val == "import":
            imp_line = t.line
            j = i + 1
            is_static = False
            if j < n and code[j].kind == "KW" and code[j].val == "static":
                is_static = True
                j += 1
            qname, j, _ = _read_qualified_name(code, j, n)
            is_wild = False
            if j + 1 < n and code[j].kind == "OP" and code[j].val == "." and code[j + 1].kind == "OP" and code[j + 1].val == "*":
                is_wild = True
                j += 2
            if qname:
                if is_static and is_wild:
                    imports.append(("static_wildcard", qname, imp_line))
                elif is_static:
                    imports.append(("static", qname, imp_line))
                elif is_wild:
                    imports.append(("wildcard", qname, imp_line))
                else:
                    imports.append(("type", qname, imp_line))
            while j < n and not (code[j].kind == "OP" and code[j].val == ";"):
                j += 1
            i = min(j + 1, n)
            continue

        # module-info.java: `[open] module com.example { ... }`
        if (
            (t.kind == "IDENT" and t.val == "module")
            or (t.kind == "IDENT" and t.val == "open" and i + 1 < n and code[i + 1].kind == "IDENT" and code[i + 1].val == "module")
        ):
            j = i + 1
            while j < n and not (code[j].kind == "OP" and code[j].val == "{"):
                j += 1
            i = (_find_matching(code, j, "{", "}", n) + 1) if j < n else n
            continue

        decl_start = i
        j, _, _, anno_refs = _skip_annotations_and_modifiers(code, i, n)
        if j < n and code[j].kind == "KW" and code[j].val == "package":
            i = j
            continue
        raw_kind, name_idx = _is_type_decl_at(code, j, n)
        if raw_kind is not None:
            i = _parse_type_decl(
                code, decl_start, j, raw_kind, name_idx, n,
                lines, comments_by_end, [], decls, anno_refs,
            )
            continue

        if j < n and code[j].kind == "OP" and code[j].val == "{":
            i = _find_matching(code, j, "{", "}", n) + 1
            continue
        i = max(i + 1, j)

    return {
        "path": path,
        "pkg": pkg_name,
        "imports": imports,
        "decls": decls,
        "code": code,
        "lines": lines,
    }


def _collect_local_var_types(
    code: list[Tok],
    b_lo: int,
    b_hi: int,
    resolve_type,
) -> dict[str, str]:
    """Lightweight scan for local variable declarations (`[final] Type[<...>] varName`,
    `var varName = new Type(...)`, and `catch (MyEx e)`) inside a method body."""
    locals_map: dict[str, str] = {}
    j = b_lo + 1
    while j < b_hi:
        tk = code[j]
        prev = code[j - 1]
        at_stmt = (prev.kind == "OP" and prev.val in ("{", ";", "(")) or (prev.kind == "KW" and prev.val == "final")
        if at_stmt and tk.kind == "IDENT":
            # Java 10+ `var x = new Type(...)`
            if (
                tk.val == "var"
                and j + 3 < b_hi
                and code[j + 1].kind == "IDENT"
                and code[j + 2].kind == "OP"
                and code[j + 2].val == "="
                and code[j + 3].kind == "KW"
                and code[j + 3].val == "new"
                and j + 4 < b_hi
                and code[j + 4].kind == "IDENT"
            ):
                tname, k_after, _ = _read_qualified_name(code, j + 4, b_hi)
                resolved = resolve_type(tname)
                if resolved:
                    locals_map.setdefault(code[j + 1].val, resolved)
                j = k_after
                continue
            if tk.val != "var":
                tname, k, _ = _read_qualified_name(code, j, b_hi)
                while k < b_hi:
                    if code[k].kind == "OP" and code[k].val == "<":
                        end_a = _find_matching_angle(code, k, b_hi)
                        if end_a is not None:
                            k = end_a + 1
                            continue
                        break
                    if code[k].kind == "OP" and code[k].val == "." and k + 1 < b_hi and code[k + 1].kind == "IDENT":
                        sub, k, _ = _read_qualified_name(code, k + 1, b_hi)
                        if sub:
                            tname = f"{tname}.{sub}"
                        continue
                    if code[k].kind == "OP" and code[k].val == "[" and k + 1 < b_hi and code[k + 1].val == "]":
                        k += 2
                        continue
                    break
                if (
                    k < b_hi
                    and code[k].kind == "IDENT"
                    and k + 1 < b_hi
                    and code[k + 1].kind == "OP"
                    and code[k + 1].val in ("=", ";", ":", ",", ")")
                ):
                    resolved = resolve_type(tname)
                    if resolved:
                        locals_map.setdefault(code[k].val, resolved)
                    j = k + 1
                    continue
        j += 1
    return locals_map


def _is_anon_method_decl(code: list[Tok], ident_idx: int, b_lo: int, b_hi: int) -> bool:
    """True when `code[ident_idx]` followed by `(...)` looks like a method declaration
    inside an anonymous or local class rather than a call expression."""
    if ident_idx > b_lo:
        prev = code[ident_idx - 1]
        if prev.kind == "KW" and (prev.val in JAVA_PRIMITIVES or prev.val in JAVA_MODIFIERS):
            return True
    if ident_idx + 1 < b_hi and code[ident_idx + 1].kind == "OP" and code[ident_idx + 1].val == "(":
        end_p = _find_matching(code, ident_idx + 1, "(", ")", b_hi)
        if end_p + 1 < b_hi:
            nxt = code[end_p + 1]
            if (nxt.kind == "OP" and nxt.val == "{") or (nxt.kind == "KW" and nxt.val == "throws"):
                return True
    return False


def run(repo: str, cfg, files: list[str], log=print) -> IndexData:
    """Index Java files in `repo` and return an IndexData instance."""
    data = IndexData(indexer="java-stdlib")
    if not files:
        return data

    # Pass 1: parse all .java files
    parsed_files: dict[str, dict] = {}
    pkg_files: dict[str, list[str]] = defaultdict(list)

    for p in files:
        full = os.path.join(repo, p)
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            data.warnings.append(f"{p}: could not read ({e})")
            continue
        data.paths.add(p)
        pf = _parse_java_file(p, text)
        parsed_files[p] = pf
        pkg_files[pf["pkg"]].append(p)

    # Pass 2: register all types and members with deterministic, overload- & multi-module-safe keys
    fqn_to_type: dict[str, str] = {}
    pkg_top_types: dict[str, dict[str, str]] = defaultdict(dict)
    type_nested: dict[str, dict[str, str]] = defaultdict(dict)
    type_members: dict[str, dict[str, list[tuple[int | None, str]]]] = defaultdict(lambda: defaultdict(list))
    type_ctors: dict[str, list[tuple[int, str]]] = defaultdict(list)
    type_to_file: dict[str, str] = {}
    file_decl_keys: dict[str, list[tuple[dict, str, str | None]]] = defaultdict(list)
    file_type_maps: dict[str, dict[tuple[str, ...], str]] = {}

    for p in sorted(parsed_files):
        pf = parsed_files[p]
        pkg = pf["pkg"]
        decls = pf["decls"]

        overload_counts: dict[tuple[tuple[str, ...], str, str], int] = defaultdict(int)
        for d in decls:
            if d["kind"] in ("method", "constructor"):
                overload_counts[(tuple(d["enclosing"]), d["kind"], d["name"])] += 1

        used_keys: set[str] = set()
        type_path_to_key: dict[tuple[str, ...], str] = {}

        for d in decls:
            kind = d["kind"]
            name = d["name"]
            enclosing = tuple(d["enclosing"])
            tpath = tuple(d["type_path"])
            parent_key = type_path_to_key.get(enclosing) if enclosing else None

            if kind in ("class", "interface", "enum"):
                dotted = ".".join(tpath)
                fqn = f"{pkg}.{dotted}" if pkg else dotted
                base_key = f"{parent_key}.{name}" if parent_key else (f"java:{pkg}:{dotted}" if pkg else f"java::{dotted}")
                key = base_key
                if key in data.symbols or key in used_keys:
                    key = f"{base_key}@{p}:{d['start'][0]}"
                used_keys.add(key)
                type_path_to_key[tpath] = key
                fqn_to_type.setdefault(fqn, key)
                type_to_file[key] = p
                if not enclosing:
                    pkg_top_types[pkg].setdefault(name, key)
                elif parent_key:
                    type_nested[parent_key].setdefault(name, key)
                    type_members[parent_key][name].append((None, key))
                qname = fqn
            else:
                parent_dotted = ".".join(enclosing)
                base_prefix = parent_key or (f"java:{pkg}:{parent_dotted}" if pkg else f"java::{parent_dotted}")
                qname = f"{pkg}.{parent_dotted}.{name}" if pkg else f"{parent_dotted}.{name}"
                if kind in ("method", "constructor"):
                    arity = d.get("arity_override")
                    if arity is None:
                        arity = len(d.get("params") or [])
                    if overload_counts[(enclosing, kind, name)] > 1:
                        ptypes = ",".join((pt.rsplit(".", 1)[-1] for pt, _, _, _ in (d.get("params") or [])))
                        suffix = f"({ptypes})" if ptypes else f"#{arity}"
                        base_key = f"{base_prefix}.{name}{suffix}"
                    else:
                        base_key = f"{base_prefix}.{name}"
                    key = base_key
                    if key in data.symbols or key in used_keys:
                        key = f"{base_key}@{p}:{d['start'][0]}"
                    used_keys.add(key)
                    if parent_key:
                        if kind == "constructor":
                            type_ctors[parent_key].append((arity, key))
                        else:
                            type_members[parent_key][name].append((arity, key))
                else:
                    base_key = f"{base_prefix}.{name}"
                    key = base_key
                    if key in data.symbols or key in used_keys:
                        key = f"{base_key}@{p}:{d['start'][0]}"
                    used_keys.add(key)
                    if parent_key:
                        type_members[parent_key][name].append((None, key))

            rec = SymbolRec(
                key=key,
                name=name,
                qualified_name=qname,
                kind=kind,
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
            file_decl_keys[p].append((d, key, parent_key))
            nl, nc = d["name_pos"]
            data.occurrences.add(
                OccRec(key, p, nl, nc, nl, nc + len(name), "definition" if d["is_def"] else "declaration", parent_key)
            )

        file_type_maps[p] = type_path_to_key

    # Primary non-test file per package (for wildcard `import pkg.*;` includes edges)
    pkg_primary: dict[str, str] = {}
    for pkg, flist in pkg_files.items():
        non_test = [x for x in flist if "test" not in x.lower()]
        pkg_primary[pkg] = min(non_test) if non_test else min(flist)

    # Pass 3a: resolve imports, extends/implements (`inherits`), and field types
    file_env: dict[str, dict] = {}
    type_supers: dict[str, list[str]] = defaultdict(list)
    type_field_types: dict[str, dict[str, str]] = defaultdict(dict)
    inherit_sites: set[tuple[str, str, int, int]] = set()

    for p in sorted(parsed_files):
        pf = parsed_files[p]
        pkg = pf["pkg"]
        imported_types: dict[str, str] = {}
        wildcard_pkgs: list[str] = []
        static_imports: dict[str, tuple[str, str]] = {}
        static_wildcard_types: list[str] = []

        for imp_kind, target, imp_line in pf["imports"]:
            if imp_kind == "type":
                tkey = fqn_to_type.get(target)
                if tkey:
                    simple = target.rsplit(".", 1)[-1]
                    imported_types[simple] = tkey
                    dst_f = type_to_file.get(tkey)
                    if dst_f and dst_f != p:
                        data.relationships.add(RelRec("includes", src_path=p, dst_path=dst_f, site_path=p, site_line=imp_line))
                else:
                    data.facts.append(FactRec("external_use", target, path=p, line=imp_line, source="java-stdlib"))
            elif imp_kind == "wildcard":
                if target in pkg_top_types:
                    wildcard_pkgs.append(target)
                    dst_f = pkg_primary.get(target)
                    if dst_f and dst_f != p:
                        data.relationships.add(RelRec("includes", src_path=p, dst_path=dst_f, site_path=p, site_line=imp_line))
                else:
                    data.facts.append(FactRec("external_use", f"{target}.*", path=p, line=imp_line, source="java-stdlib"))
            elif imp_kind == "static":
                if "." in target:
                    cls_fqn, mem_name = target.rsplit(".", 1)
                    tkey = fqn_to_type.get(cls_fqn)
                    if tkey:
                        static_imports[mem_name] = (tkey, mem_name)
                        dst_f = type_to_file.get(tkey)
                        if dst_f and dst_f != p:
                            data.relationships.add(RelRec("includes", src_path=p, dst_path=dst_f, site_path=p, site_line=imp_line))
                    else:
                        data.facts.append(FactRec("external_use", target, path=p, line=imp_line, source="java-stdlib"))
            elif imp_kind == "static_wildcard":
                tkey = fqn_to_type.get(target)
                if tkey:
                    static_wildcard_types.append(tkey)
                    dst_f = type_to_file.get(tkey)
                    if dst_f and dst_f != p:
                        data.relationships.add(RelRec("includes", src_path=p, dst_path=dst_f, site_path=p, site_line=imp_line))
                else:
                    data.facts.append(FactRec("external_use", f"{target}.*", path=p, line=imp_line, source="java-stdlib"))

        file_env[p] = {
            "pkg": pkg,
            "imported_types": imported_types,
            "wildcard_pkgs": wildcard_pkgs,
            "static_imports": static_imports,
            "static_wildcard_types": static_wildcard_types,
        }

    def _resolve_type(name: str, env: dict, enclosing_keys: list[str]) -> str | None:
        if not name or name in JAVA_PRIMITIVES:
            return None
        if name in fqn_to_type:
            return fqn_to_type[name]
        if "." in name:
            head, tail = name.split(".", 1)
            head_key = _resolve_type(head, env, enclosing_keys)
            if head_key:
                cur = head_key
                for part in tail.split("."):
                    cur = type_nested.get(cur, {}).get(part)
                    if not cur:
                        return None
                return cur
            return None
        for ek in reversed(enclosing_keys):
            hit = type_nested.get(ek, {}).get(name)
            if hit:
                return hit
        hit = env["imported_types"].get(name)
        if hit:
            return hit
        hit = pkg_top_types.get(env["pkg"], {}).get(name)
        if hit:
            return hit
        for wp in env["wildcard_pkgs"]:
            hit = pkg_top_types.get(wp, {}).get(name)
            if hit:
                return hit
        return None

    def _enclosing_keys_for(path: str, d: dict, skey: str) -> list[str]:
        tmap = file_type_maps.get(path, {})
        out: list[str] = []
        prefix: list[str] = []
        for part in d["enclosing"]:
            prefix.append(part)
            tk = tmap.get(tuple(prefix))
            if tk:
                out.append(tk)
        if d["kind"] in ("class", "interface", "enum"):
            out.append(skey)
        return out

    # Populate `type_supers`, `inherits` edges, and `type_field_types`
    for p in sorted(parsed_files):
        env = file_env[p]
        for d, skey, parent_key in file_decl_keys[p]:
            enclosing_keys = _enclosing_keys_for(p, d, skey)
            if d["kind"] in ("class", "interface", "enum"):
                for sup_name, sline, scol in d.get("supers") or []:
                    sup_key = _resolve_type(sup_name, env, enclosing_keys)
                    if sup_key and sup_key != skey:
                        type_supers[skey].append(sup_key)
                        inherit_sites.add((skey, sup_key, sline, scol))
                        data.relationships.add(RelRec("inherits", src_key=skey, dst_key=sup_key, site_path=p, site_line=sline, site_col=scol))
                        simple_len = len(sup_name.rsplit(".", 1)[-1])
                        data.occurrences.add(OccRec(sup_key, p, sline, scol, sline, scol + simple_len, "reference", skey))
            elif d["kind"] in ("field", "enumerator") and parent_key and d.get("field_type"):
                ft_key = _resolve_type(d["field_type"], env, enclosing_keys)
                if ft_key:
                    type_field_types[parent_key][d["name"]] = ft_key

    def _pick_overload(cands: list[tuple[int | None, str]], arity: int | None) -> str | None:
        if not cands:
            return None
        if arity is None:
            # Prefer non-callable members (fields/enum constants/nested types) over methods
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

    def _emit_ref(src_key: str, dst_key: str, rel_kind: str, path: str, tok: Tok) -> None:
        if not dst_key or dst_key == src_key:
            return
        data.relationships.add(RelRec(rel_kind, src_key=src_key, dst_key=dst_key, site_path=path, site_line=tok.line, site_col=tok.col))
        data.occurrences.add(OccRec(dst_key, path, tok.line, tok.col, tok.end_line, tok.end_col, "reference", src_key))

    # Pass 3b: annotations, signature type refs, method/constructor body calls, uses, occurrences, statements
    for p in sorted(parsed_files):
        pf = parsed_files[p]
        env = file_env[p]
        code = pf["code"]

        for d, skey, parent_key in file_decl_keys[p]:
            enclosing_keys = _enclosing_keys_for(p, d, skey)
            cur_type = enclosing_keys[-1] if enclosing_keys else parent_key

            # Annotation references `@MyAnno` / `@pkg.MyAnno`
            for aname, al, ac in d.get("anno_refs") or []:
                akey = _resolve_type(aname, env, enclosing_keys)
                if akey and akey != skey:
                    simple_len = len(aname.rsplit(".", 1)[-1])
                    data.relationships.add(RelRec("uses", src_key=skey, dst_key=akey, site_path=p, site_line=al, site_col=ac))
                    data.occurrences.add(OccRec(akey, p, al, ac, al, ac + simple_len, "reference", skey))

            # Signature type references -> `uses` (resolving qualified and `Outer<T>.Inner` chains)
            sr = d.get("sig_range")
            if sr:
                s_lo, s_hi = sr
                k = s_lo
                while k < s_hi:
                    tk = code[k]
                    if tk.kind == "IDENT":
                        qname, k_next, last_tok = _read_qualified_name(code, k, s_hi)
                        if last_tok is not None and (last_tok.line, last_tok.col) != d["name_pos"]:
                            dst_k = _resolve_type(qname, env, enclosing_keys)
                            if dst_k and dst_k != skey and (skey, dst_k, last_tok.line, last_tok.col) not in inherit_sites:
                                _emit_ref(skey, dst_k, "uses", p, last_tok)
                            # Follow `Outer<Args>.Inner` nested type after generic args
                            if dst_k and k_next < s_hi and code[k_next].kind == "OP" and code[k_next].val == "<":
                                end_a = _find_matching_angle(code, k_next, s_hi)
                                if (
                                    end_a is not None
                                    and end_a + 2 < s_hi
                                    and code[end_a + 1].kind == "OP"
                                    and code[end_a + 1].val == "."
                                    and code[end_a + 2].kind == "IDENT"
                                ):
                                    inner_tok = code[end_a + 2]
                                    inner_k = type_nested.get(dst_k, {}).get(inner_tok.val)
                                    if inner_k and inner_k != skey and (skey, inner_k, inner_tok.line, inner_tok.col) not in inherit_sites:
                                        _emit_ref(skey, inner_k, "uses", p, inner_tok)
                        k = k_next
                        continue
                    k += 1

            # Method / constructor body analysis
            br = d.get("body_range")
            if not br:
                continue
            b_lo, b_hi = br
            stmts = _extract_statements(code, b_lo, b_hi)
            if stmts:
                data.statements[(p, skey)] = stmts

            var_types: dict[str, str] = {}
            for ptype, pname, _, _ in d.get("params") or []:
                if pname:
                    pt_key = _resolve_type(ptype, env, enclosing_keys)
                    if pt_key:
                        var_types[pname] = pt_key
            local_types = _collect_local_var_types(
                code, b_lo, b_hi,
                lambda tn, _e=env, _ek=enclosing_keys: _resolve_type(tn, _e, _ek),
            )
            for vn, vtk in local_types.items():
                var_types.setdefault(vn, vtk)

            k = b_lo + 1
            while k < b_hi:
                tk = code[k]

                # `new TypeName[<...>](args)`
                if tk.kind == "KW" and tk.val == "new" and k + 1 < b_hi and code[k + 1].kind == "IDENT":
                    qname, after_t, last_tok = _read_qualified_name(code, k + 1, b_hi)
                    tkey = _resolve_type(qname, env, enclosing_keys)
                    if tkey and last_tok is not None:
                        p_idx = after_t
                        if p_idx < b_hi and code[p_idx].kind == "OP" and code[p_idx].val == "<":
                            end_a = _find_matching_angle(code, p_idx, b_hi)
                            if end_a is not None:
                                p_idx = end_a + 1
                        if p_idx < b_hi and code[p_idx].kind == "OP" and code[p_idx].val == "(":
                            arity = _count_call_args(code, p_idx, b_hi)
                            ctor_k = _pick_overload(type_ctors.get(tkey, []), arity)
                            target_k = ctor_k or tkey
                            _emit_ref(skey, target_k, "calls" if ctor_k else "uses", p, last_tok)
                        else:
                            _emit_ref(skey, tkey, "uses", p, last_tok)
                    k = after_t
                    continue

                # Explicit constructor delegation `this(args)` / `super(args)`
                if (
                    tk.kind == "KW"
                    and tk.val in ("this", "super")
                    and d["kind"] == "constructor"
                    and k + 1 < b_hi
                    and code[k + 1].kind == "OP"
                    and code[k + 1].val == "("
                    and cur_type
                ):
                    arity = _count_call_args(code, k + 1, b_hi)
                    ctor_k = None
                    if tk.val == "this":
                        ctor_k = _pick_overload(type_ctors.get(cur_type, []), arity)
                    else:
                        for sup in type_supers.get(cur_type, ()):
                            ctor_k = _pick_overload(type_ctors.get(sup, []), arity)
                            if ctor_k:
                                break
                    if ctor_k and ctor_k != skey:
                        _emit_ref(skey, ctor_k, "calls", p, tk)
                    k += 1
                    continue

                # Method reference `lhs::rhs` (Type::method, Type::new, this::m, super::m, var::m, field::m)
                if (
                    (tk.kind == "IDENT" or (tk.kind == "KW" and tk.val in ("this", "super")))
                    and k + 2 < b_hi
                    and code[k + 1].kind == "OP"
                    and code[k + 1].val == "::"
                    and (code[k + 2].kind == "IDENT" or (code[k + 2].kind == "KW" and code[k + 2].val == "new"))
                ):
                    rhs = code[k + 2]
                    recv_t = None
                    if tk.kind == "KW" and tk.val == "this":
                        recv_t = cur_type
                    elif tk.kind == "KW" and tk.val == "super" and cur_type:
                        supers_list = type_supers.get(cur_type, [])
                        recv_t = supers_list[0] if supers_list else None
                    else:
                        recv_t = _resolve_type(tk.val, env, enclosing_keys)
                        if recv_t:
                            _emit_ref(skey, recv_t, "uses", p, tk)
                        else:
                            recv_t = var_types.get(tk.val)
                            if not recv_t and cur_type:
                                recv_t = _lookup_field_type(cur_type, tk.val)
                    if recv_t:
                        if rhs.kind == "KW" and rhs.val == "new":
                            ctor_k = _pick_overload(type_ctors.get(recv_t, []), None)
                            if ctor_k:
                                _emit_ref(skey, ctor_k, "uses", p, rhs)
                        else:
                            # Prefer a method member for `::method`
                            cands = type_members.get(recv_t, {}).get(rhs.val)
                            dst_k = None
                            if cands:
                                dst_k = _pick_overload(cands, 0)
                            if not dst_k:
                                dst_k = _lookup_member(recv_t, rhs.val, 0)
                            if dst_k:
                                _emit_ref(skey, dst_k, "uses", p, rhs)
                    k += 3
                    continue

                # Dotted chain starting with `this.a.b...`, `super.a.b...`, or `ident.a.b...`
                if (
                    (tk.kind == "IDENT" or (tk.kind == "KW" and tk.val in ("this", "super")))
                    and k + 2 < b_hi
                    and code[k + 1].kind == "OP"
                    and code[k + 1].val == "."
                    and code[k + 2].kind == "IDENT"
                ):
                    prev_op = code[k - 1].val if k > b_lo and code[k - 1].kind == "OP" else ""
                    if prev_op not in (".", "::"):
                        # Collect full dotted ident chain `seg0.seg1.seg2...`
                        segs: list[Tok] = [tk]
                        m = k + 1
                        while m + 1 < b_hi and code[m].kind == "OP" and code[m].val == "." and code[m + 1].kind == "IDENT":
                            segs.append(code[m + 1])
                            m += 2
                        # Determine initial receiver type from segs[0] (or longest FQN prefix `com.foo.Bar`)
                        recv_t: str | None = None
                        start_seg = 1
                        if tk.kind == "KW" and tk.val == "this":
                            recv_t = cur_type
                        elif tk.kind == "KW" and tk.val == "super" and cur_type:
                            # Handle first segment against supertypes
                            rhs = segs[1]
                            is_call_1 = (len(segs) == 2 and m < b_hi and code[m].kind == "OP" and code[m].val == "(")
                            arity_1 = _count_call_args(code, m, b_hi) if is_call_1 else None
                            for sup in type_supers.get(cur_type, ()):
                                dst_k = _lookup_member(sup, rhs.val, arity_1)
                                if dst_k:
                                    _emit_ref(skey, dst_k, "calls" if is_call_1 else "uses", p, rhs)
                                    recv_t = _lookup_field_type(sup, rhs.val)
                                    break
                            start_seg = 2
                        else:
                            # Try longest prefix matching a known FQN type (e.g. `com.example.util.Ids.nextId`)
                            for pref_len in range(len(segs), 0, -1):
                                pref_name = ".".join(s.val for s in segs[:pref_len])
                                t_hit = _resolve_type(pref_name, env, enclosing_keys)
                                if t_hit:
                                    recv_t = t_hit
                                    _emit_ref(skey, t_hit, "uses", p, segs[pref_len - 1])
                                    start_seg = pref_len
                                    break
                            if recv_t is None:
                                recv_t = var_types.get(tk.val)
                                if not recv_t and cur_type:
                                    recv_t = _lookup_field_type(cur_type, tk.val)
                                    if recv_t:
                                        fld_k = _lookup_member(cur_type, tk.val, None)
                                        if fld_k:
                                            _emit_ref(skey, fld_k, "uses", p, tk)

                        # Walk remaining segments in the chain
                        for si in range(start_seg, len(segs)):
                            if not recv_t:
                                break
                            seg = segs[si]
                            is_last = si == len(segs) - 1
                            is_call = is_last and m < b_hi and code[m].kind == "OP" and code[m].val == "("
                            arity = _count_call_args(code, m, b_hi) if is_call else None
                            nested_k = type_nested.get(recv_t, {}).get(seg.val)
                            if nested_k and not is_call:
                                _emit_ref(skey, nested_k, "uses", p, seg)
                                recv_t = nested_k
                                continue
                            dst_k = _lookup_member(recv_t, seg.val, arity)
                            if dst_k:
                                _emit_ref(skey, dst_k, "calls" if is_call else "uses", p, seg)
                            recv_t = None if is_call else _lookup_field_type(recv_t, seg.val)
                        k = m
                        continue

                # Unqualified call or reference (not preceded by `.` or `::`)
                if tk.kind == "IDENT":
                    prev_op = code[k - 1].val if k > b_lo and code[k - 1].kind == "OP" else ""
                    if prev_op not in (".", "::"):
                        is_call = k + 1 < b_hi and code[k + 1].kind == "OP" and code[k + 1].val == "("
                        if is_call and _is_anon_method_decl(code, k, b_lo, b_hi):
                            k += 1
                            continue
                        arity = _count_call_args(code, k + 1, b_hi) if is_call else None
                        dst_k = None
                        if is_call:
                            for ek in reversed(enclosing_keys):
                                dst_k = _lookup_member(ek, tk.val, arity)
                                if dst_k:
                                    break
                            if not dst_k and tk.val in env["static_imports"]:
                                st_type, st_mem = env["static_imports"][tk.val]
                                dst_k = _lookup_member(st_type, st_mem, arity)
                            if not dst_k:
                                for sw_type in env["static_wildcard_types"]:
                                    dst_k = _lookup_member(sw_type, tk.val, arity)
                                    if dst_k:
                                        break
                        else:
                            dst_k = _resolve_type(tk.val, env, enclosing_keys)
                            if not dst_k and tk.val not in var_types and cur_type:
                                dst_k = _lookup_member(cur_type, tk.val, None)
                            if not dst_k and tk.val in env["static_imports"]:
                                st_type, st_mem = env["static_imports"][tk.val]
                                dst_k = _lookup_member(st_type, st_mem, None)
                            if not dst_k:
                                for sw_type in env["static_wildcard_types"]:
                                    dst_k = _lookup_member(sw_type, tk.val, None)
                                    if dst_k:
                                        break
                        if dst_k:
                            _emit_ref(skey, dst_k, "calls" if is_call else "uses", p, tk)

                k += 1

    log(f"java: {len(data.paths)} files, {len(data.symbols)} symbols, {len(data.relationships)} relationships")
    return data
