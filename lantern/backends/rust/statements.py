"""Structured Rust function-body statement extractor.

Single-pass O(n) token-based parser producing Lantern's standard statement rows:
    [start_line, end_line, kind, parent_idx, parts]
Fail-soft on malformed or truncated Rust source.
"""

from __future__ import annotations

from lantern.backends.rust.lexer import Token, strip_raw

_MAX_DEPTH = 32
_MAX_HEAD_LEN = 120
_MAX_LHS_LEN = 80

_THROW_MACROS = frozenset({"panic", "unreachable", "unimplemented", "todo"})

_CALL_SKIP_KEYWORDS = frozenset({
    "if",
    "else",
    "for",
    "while",
    "loop",
    "match",
    "return",
    "break",
    "continue",
    "let",
    "in",
    "as",
    "where",
    "unsafe",
    "async",
    "await",
    "move",
    "ref",
    "mut",
    "const",
    "static",
    "fn",
    "pub",
    "crate",
    "mod",
    "struct",
    "enum",
    "trait",
    "impl",
    "type",
    "use",
    "extern",
})

_ASSIGN_OPS = frozenset({
    "=",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
})

_CONTINUATION_PUNCTS = frozenset({
    ".",
    "?",
    "::",
    "+",
    "-",
    "*",
    "/",
    "%",
    "==",
    "!=",
    "<",
    ">",
    "&&",
    "||",
    "&",
    "|",
    "^",
})

_CLOSURE_PREV_TOKS = frozenset({
    "(",
    "[",
    "{",
    ",",
    "=",
    ":",
    ";",
    "=>",
    "&&",
    "||",
    "!",
    "return",
    "break",
    "move",
    "async",
    "in",
})


def _build_match_map(tokens: list[Token], start: int, end: int) -> dict[int, int]:
    """Precompute matching delimiter indices for (), [], {} in a single O(n) pass."""
    stacks: dict[str, list[int]] = {"(": [], "[": [], "{": []}
    close_to_open = {")": "(", "]": "[", "}": "{"}
    matches: dict[int, int] = {}
    for i in range(start, end + 1):
        t = tokens[i].text
        if t in stacks:
            stacks[t].append(i)
        elif t in close_to_open:
            st = stacks[close_to_open[t]]
            if st:
                matches[st.pop()] = i
    return matches


def _snippet(
    tokens: list[Token],
    lines: list[str],
    start: int,
    end: int,
    max_len: int = _MAX_HEAD_LEN,
) -> str:
    """Extract a normalized single-line source snippet for tokens[start:end]."""
    if start >= end:
        return ""
    first = tokens[start]
    last = tokens[end - 1]
    raw = ""
    if lines and 1 <= first.line <= len(lines) and 1 <= last.end_line <= len(lines):
        if first.line == last.end_line:
            raw = lines[first.line - 1][max(0, first.col - 1) : max(0, last.end_col - 1)]
        else:
            chunks = [lines[first.line - 1][max(0, first.col - 1) :]]
            for ln in range(first.line, last.end_line - 1):
                chunks.append(lines[ln])
            chunks.append(lines[last.end_line - 1][: max(0, last.end_col - 1)])
            raw = " ".join(chunks)
    if not raw:
        raw = " ".join(tokens[k].text for k in range(start, end))
    text = " ".join(raw.split())
    if len(text) > max_len:
        return text[:max_len]
    return text


def _skip_attrs(
    tokens: list[Token],
    i: int,
    end: int,
    match_close: dict[int, int],
) -> int:
    """Advance past leading outer (#[...]) and inner (#![...]) attributes."""
    while i < end and tokens[i].text == "#":
        if i + 1 < end and tokens[i + 1].text == "[":
            close = match_close.get(i + 1)
            if close is not None and close < end:
                i = close + 1
                continue
        elif i + 2 < end and tokens[i + 1].text == "!" and tokens[i + 2].text == "[":
            close = match_close.get(i + 2)
            if close is not None and close < end:
                i = close + 1
                continue
        break
    return i


def _jump_delim(
    tokens: list[Token],
    i: int,
    end: int,
    match_close: dict[int, int],
) -> int:
    """If tokens[i] opens (), [], or {} with a match inside end, jump past it."""
    close = match_close.get(i)
    if close is not None and close < end:
        return close + 1
    return i + 1


def _skip_closure_body(
    tokens: list[Token],
    k: int,
    end: int,
    match_close: dict[int, int],
) -> int:
    """Advance from the start of a closure body past its expression or block."""
    if k < end and tokens[k].text == "->":
        k += 1
        while k < end and tokens[k].text != "{":
            t = tokens[k].text
            if t in ("(", "[", "{"):
                k = _jump_delim(tokens, k, end, match_close)
            elif t in (";", ",", ")", "]"):
                return k
            else:
                k += 1
    if k < end and tokens[k].text == "{":
        return _jump_delim(tokens, k, end, match_close)
    while k < end:
        t = tokens[k].text
        if t in ("(", "[", "{"):
            k = _jump_delim(tokens, k, end, match_close)
        elif t in (",", ")", "]", "}", ";"):
            return k
        else:
            k += 1
    return k


def _count_try_ops(
    tokens: list[Token],
    start: int,
    end: int,
    match_close: dict[int, int],
) -> int:
    """Count postfix '?' try operators in tokens[start:end], skipping blocks and closures."""
    count = 0
    k = start
    while k < end:
        t = tokens[k].text
        if t == "{":
            k = _jump_delim(tokens, k, end, match_close)
            continue
        if t == "||":
            prev = tokens[k - 1].text if k > start else "("
            if prev in _CLOSURE_PREV_TOKS:
                k = _skip_closure_body(tokens, k + 1, end, match_close)
                continue
        elif t == "|":
            prev = tokens[k - 1].text if k > start else "("
            if prev in _CLOSURE_PREV_TOKS:
                p = k + 1
                found_close = False
                while p < end:
                    pt = tokens[p].text
                    if pt == "|":
                        found_close = True
                        break
                    if pt in ("(", "[", "{"):
                        p = _jump_delim(tokens, p, end, match_close)
                    elif pt in (";", "}"):
                        break
                    else:
                        p += 1
                if found_close:
                    k = _skip_closure_body(tokens, p + 1, end, match_close)
                    continue
        elif (
            t == "?"
            and k > start
            and tokens[k - 1].text not in (":", "+", "(", ",", "<", "=", "dyn")
            and not (
                k + 1 < end and tokens[k + 1].kind == "IDENT" and tokens[k + 1].text == "Sized"
            )
        ):
            count += 1
        k += 1
    return count


def _extract_call_name(
    tokens: list[Token],
    start: int,
    end: int,
    match_close: dict[int, int],
) -> str:
    """Return the first meaningful callee or macro name in tokens[start:end]."""
    k = start
    while k < end:
        t = tokens[k]
        if t.text == "{":
            k = _jump_delim(tokens, k, end, match_close)
            continue
        if t.kind == "IDENT" and t.text not in _CALL_SKIP_KEYWORDS:
            j = k + 1
            # Skip turbofish ::<...>
            if j + 1 < end and tokens[j].text == "::" and tokens[j + 1].text == "<":
                g = j + 2
                depth = 1
                while g < end and depth > 0:
                    gt = tokens[g].text
                    if gt == "<":
                        depth += 1
                    elif gt == ">":
                        depth -= 1
                    elif gt in ("(", "[", "{"):
                        g = _jump_delim(tokens, g, end, match_close)
                        continue
                    elif gt in (";", "}"):
                        break
                    g += 1
                if depth == 0:
                    j = g
            is_call = j < end and tokens[j].text == "("
            is_macro = (
                j + 1 < end
                and tokens[j].text == "!"
                and tokens[j + 1].text in ("(", "[", "{")
            )
            if is_call or is_macro:
                # Walk backwards across path/method chain (foo::bar or self.client.send)
                head_i = k
                while head_i >= start + 2 and tokens[head_i - 1].text in ("::", "."):
                    if tokens[head_i - 2].kind == "IDENT":
                        head_i -= 2
                    else:
                        break
                parts = [tokens[p].text for p in range(head_i, k + 1)]
                name = "".join(parts) + ("!" if is_macro else "")
                return name[:_MAX_LHS_LEN]
        k += 1
    return ""


def _is_throw_macro(tokens: list[Token], start: int, end: int) -> bool:
    """Return True if tokens[start:end] starts with panic!/unreachable!/unimplemented!/todo!."""
    k = start
    if k < end and tokens[k].text == "::":
        k += 1
    last_ident: str | None = None
    while k < end and tokens[k].kind == "IDENT":
        last_ident = strip_raw(tokens[k].text)
        k += 1
        if k < end and tokens[k].text == "::":
            k += 1
        else:
            break
    return (
        last_ident in _THROW_MACROS
        and k + 1 < end
        and tokens[k].text == "!"
        and tokens[k + 1].text in ("(", "[", "{")
    )


def _match_braced_macro_end(
    tokens: list[Token],
    start: int,
    end: int,
    match_close: dict[int, int],
) -> int | None:
    """If tokens[start:] begins with `path! { ... }`, return end index after '}' (and optional ';')."""
    k = start
    if k < end and tokens[k].text == "::":
        k += 1
    saw_ident = False
    while k < end and tokens[k].kind == "IDENT":
        saw_ident = True
        k += 1
        if k < end and tokens[k].text == "::":
            k += 1
        else:
            break
    if not saw_ident or k + 1 >= end or tokens[k].text != "!" or tokens[k + 1].text != "{":
        return None
    close = match_close.get(k + 1)
    if close is None or close >= end:
        return None
    nxt = close + 1
    if nxt < end and tokens[nxt].text == ";":
        return nxt + 1
    if nxt < end and (
        tokens[nxt].text in _CONTINUATION_PUNCTS
        or (tokens[nxt].kind == "IDENT" and tokens[nxt].text == "as")
    ):
        return None
    return nxt


def _find_cond_lbrace(
    tokens: list[Token],
    start: int,
    end: int,
    match_close: dict[int, int],
) -> int | None:
    """Find the '{' opening an `if` or `while` body, handling `let Pat { .. } = expr` and let-chains."""
    k = start
    in_let_pat = False
    if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "let":
        in_let_pat = True
        k += 1
    while k < end:
        t = tokens[k].text
        if t in ("(", "["):
            k = _jump_delim(tokens, k, end, match_close)
            continue
        if t == "{":
            if in_let_pat:
                k = _jump_delim(tokens, k, end, match_close)
                continue
            close = match_close.get(k)
            # Handle rare `if let Some(x) = { block } { body }`
            if (
                k > start
                and tokens[k - 1].text == "="
                and close is not None
                and close + 1 < end
                and tokens[close + 1].text == "{"
            ):
                k = close + 1
                continue
            return k
        if t == "=" and in_let_pat:
            in_let_pat = False
            k += 1
            continue
        if (
            t == "&&"
            and not in_let_pat
            and k + 1 < end
            and tokens[k + 1].kind == "IDENT"
            and tokens[k + 1].text == "let"
        ):
            in_let_pat = True
            k += 2
            continue
        if t == ";":
            return None
        k += 1
    return None


def _find_for_lbrace(
    tokens: list[Token],
    start: int,
    end: int,
    match_close: dict[int, int],
) -> int | None:
    """Find the '{' opening a `for pat in iter { ... }` body, handling struct patterns before `in`."""
    k = start
    in_pat = True
    while k < end:
        t = tokens[k].text
        if t in ("(", "["):
            k = _jump_delim(tokens, k, end, match_close)
            continue
        if t == "{":
            if in_pat:
                k = _jump_delim(tokens, k, end, match_close)
                continue
            return k
        if in_pat and tokens[k].kind == "IDENT" and t == "in":
            in_pat = False
            k += 1
            continue
        if t == ";":
            return None
        k += 1
    return None


def _find_match_lbrace(
    tokens: list[Token],
    start: int,
    end: int,
    match_close: dict[int, int],
) -> int | None:
    """Find the '{' opening a `match expr { ... }` body."""
    k = start
    while k < end:
        t = tokens[k].text
        if t in ("(", "["):
            k = _jump_delim(tokens, k, end, match_close)
            continue
        if t == "{":
            close = match_close.get(k)
            if (
                k == start
                and close is not None
                and close + 1 < end
                and tokens[close + 1].text == "{"
            ):
                k = close + 1
                continue
            return k
        if t == ";":
            return None
        k += 1
    return None


def _skip_inline_if_chain(
    tokens: list[Token],
    i: int,
    end: int,
    match_close: dict[int, int],
) -> int:
    """Skip an `if ... { ... } [else if ... { ... }]* [else { ... }]` expression inside an RHS."""
    lbrace = _find_cond_lbrace(tokens, i + 1, end, match_close)
    if lbrace is None:
        return i + 1
    rbrace = match_close.get(lbrace)
    if rbrace is None or rbrace >= end:
        return i + 1
    cur = rbrace + 1
    while cur < end and tokens[cur].kind == "IDENT" and tokens[cur].text == "else":
        ej = cur + 1
        if ej < end and tokens[ej].kind == "IDENT" and tokens[ej].text == "if":
            nb = _find_cond_lbrace(tokens, ej + 1, end, match_close)
            if nb is None:
                return ej
            nc = match_close.get(nb)
            if nc is None or nc >= end:
                return nb + 1
            cur = nc + 1
        elif ej < end and tokens[ej].text == "{":
            nc = match_close.get(ej)
            if nc is None or nc >= end:
                return ej + 1
            cur = nc + 1
            break
        else:
            break
    return cur


def _detect_inner_item(
    tokens: list[Token],
    i: int,
    end: int,
    match_close: dict[int, int],
) -> str | None:
    """Detect whether tokens[i:] starts an inner item declaration.

    Returns one of "semi", "brace_or_semi", "macro_rules", or None.
    """
    j = i
    has_pub = False
    if j < end and tokens[j].kind == "IDENT" and tokens[j].text == "pub":
        has_pub = True
        j += 1
        if j < end and tokens[j].text == "(":
            j = _jump_delim(tokens, j, end, match_close)

    if j >= end or tokens[j].kind != "IDENT":
        return "semi" if has_pub else None

    kw = tokens[j].text
    if kw == "macro_rules" and j + 1 < end and tokens[j + 1].text == "!":
        return "macro_rules"

    if (
        kw == "default"
        and j + 1 < end
        and tokens[j + 1].kind == "IDENT"
        and tokens[j + 1].text in ("fn", "const", "type", "unsafe", "async", "impl")
    ):
        j += 1

    saw_const = False
    saw_extern = False
    saw_qual = False
    while j < end and tokens[j].kind == "IDENT":
        w = tokens[j].text
        if w == "const":
            if j + 1 < end and tokens[j + 1].text == "{" and not has_pub and not saw_qual:
                return None
            saw_const = True
            saw_qual = True
            j += 1
        elif w == "async":
            if j + 1 < end and (
                tokens[j + 1].text in ("{", "|", "||")
                or (tokens[j + 1].kind == "IDENT" and tokens[j + 1].text == "move")
            ):
                return None
            saw_qual = True
            j += 1
        elif w == "unsafe":
            if j + 1 < end and tokens[j + 1].text == "{" and not has_pub and not saw_qual:
                return None
            saw_qual = True
            j += 1
        elif w == "extern":
            saw_extern = True
            saw_qual = True
            j += 1
            if j < end and tokens[j].kind == "STRING":
                j += 1
        else:
            break

    if saw_extern:
        if j < end and tokens[j].kind == "IDENT" and tokens[j].text == "crate":
            return "semi"
        return "brace_or_semi"

    if j < end and tokens[j].kind == "IDENT":
        kw2 = tokens[j].text
        if kw2 in ("fn", "struct", "enum", "trait", "impl", "mod"):
            return "brace_or_semi"
        if kw2 == "union":
            if has_pub or (
                j + 2 < end
                and tokens[j + 1].kind == "IDENT"
                and tokens[j + 2].text in ("{", "<", "where")
            ):
                return "brace_or_semi"
            return None
        if kw2 in ("use", "type", "static"):
            return "semi"

    if saw_const:
        return "semi"
    if has_pub:
        return "brace_or_semi"
    return None


def _skip_inner_item(
    tokens: list[Token],
    i: int,
    end: int,
    item_kind: str,
    match_close: dict[int, int],
) -> int:
    """Skip an entire inner item starting at tokens[i] without descending into its body."""
    if item_kind == "macro_rules":
        # macro_rules! name { ... } | macro_rules! name ( ... ); | macro_rules! name [ ... ];
        k = i
        while k < end and tokens[k].text != "!":
            k += 1
        k += 1
        if k < end and tokens[k].kind == "IDENT":
            k += 1
        if k < end and tokens[k].text in ("{", "(", "["):
            open_ch = tokens[k].text
            k = _jump_delim(tokens, k, end, match_close)
            if open_ch != "{" and k < end and tokens[k].text == ";":
                k += 1
            return k
        return min(k + 1, end)

    if item_kind == "semi":
        k = i
        while k < end:
            t = tokens[k].text
            if t in ("(", "[", "{"):
                k = _jump_delim(tokens, k, end, match_close)
            elif t == ";":
                return k + 1
            else:
                k += 1
        return end

    # brace_or_semi: fn, struct, enum, union, trait, impl, mod, extern { ... }
    k = i
    while k < end:
        t = tokens[k].text
        if t in ("(", "["):
            k = _jump_delim(tokens, k, end, match_close)
        elif t == "{":
            return _jump_delim(tokens, k, end, match_close)
        elif t == ";":
            return k + 1
        else:
            k += 1
    return end


def _detect_flattenable_block(
    tokens: list[Token],
    i: int,
    end: int,
    match_close: dict[int, int],
) -> tuple[int, int] | None:
    """If tokens[i:] starts a flattenable block expression, return (lbrace, rbrace)."""
    t = tokens[i]
    lbrace: int | None = None
    if t.text == "{":
        lbrace = i
    elif t.kind == "IDENT" and t.text in ("unsafe", "const", "try"):
        if i + 1 < end and tokens[i + 1].text == "{":
            lbrace = i + 1
    elif t.kind == "IDENT" and t.text == "async":
        if i + 1 < end and tokens[i + 1].text == "{":
            lbrace = i + 1
        elif (
            i + 2 < end
            and tokens[i + 1].kind == "IDENT"
            and tokens[i + 1].text == "move"
            and tokens[i + 2].text == "{"
        ):
            lbrace = i + 2
    elif (
        t.kind == "LIFETIME"
        and i + 2 < end
        and tokens[i + 1].text == ":"
        and tokens[i + 2].text == "{"
    ):
        lbrace = i + 2

    if lbrace is None:
        return None
    rbrace = match_close.get(lbrace)
    if rbrace is None or rbrace >= end:
        return None
    # Do not flatten if the block is the receiver of a postfix/binary expression
    nxt = rbrace + 1
    if nxt < end and (
        tokens[nxt].text in _CONTINUATION_PUNCTS
        or (tokens[nxt].kind == "IDENT" and tokens[nxt].text == "as")
    ):
        return None
    return (lbrace, rbrace)


def _scan_simple_stmt_end(
    tokens: list[Token],
    start: int,
    end: int,
    match_close: dict[int, int],
) -> int:
    """Scan a simple statement to its terminating ';' (inclusive), braced macro end, or end."""
    macro_end = _match_braced_macro_end(tokens, start, end, match_close)
    if macro_end is not None:
        return macro_end
    k = start
    while k < end:
        t = tokens[k].text
        if t in ("(", "[", "{"):
            k = _jump_delim(tokens, k, end, match_close)
        elif t == ";":
            return k + 1
        else:
            k += 1
    return end


def _emit_simple_expr(
    tokens: list[Token],
    lines: list[str],
    start: int,
    stmt_end: int,
    block_end: int,
    parent: int | None,
    is_tail_block: bool,
    match_close: dict[int, int],
    out: list[list],
) -> None:
    """Classify and append a non-compound expression/jump statement."""
    if start >= stmt_end:
        return
    has_semi = tokens[stmt_end - 1].text == ";"
    stop = stmt_end - 1 if has_semi else stmt_end
    if stop <= start:
        return

    start_line = tokens[start].line
    end_line = max(start_line, tokens[stmt_end - 1].end_line)
    first = tokens[start]

    # Explicit jumps: return / break / continue
    if first.kind == "IDENT" and first.text in ("return", "break", "continue"):
        parts: dict = {}
        expr = _snippet(tokens, lines, start + 1, stop, _MAX_HEAD_LEN)
        if expr:
            parts["expr"] = expr
        if first.text in ("return", "break"):
            try_ops = _count_try_ops(tokens, start + 1, stop, match_close)
            if try_ops > 0:
                parts["try_ops"] = try_ops
        out.append([start_line, end_line, first.text, parent, parts])
        return

    # Abort macros: panic!, unreachable!, unimplemented!, todo!
    if _is_throw_macro(tokens, start, stop):
        parts = {}
        expr = _snippet(tokens, lines, start, stop, _MAX_HEAD_LEN)
        if expr:
            parts["expr"] = expr
        try_ops = _count_try_ops(tokens, start, stop, match_close)
        if try_ops > 0:
            parts["try_ops"] = try_ops
        out.append([start_line, end_line, "throw", parent, parts])
        return

    # Depth-0 implicit tail return (final expression without trailing ';')
    if is_tail_block and not has_semi and stmt_end == block_end:
        parts = {}
        expr = _snippet(tokens, lines, start, stop, _MAX_HEAD_LEN)
        if expr:
            parts["expr"] = expr
        try_ops = _count_try_ops(tokens, start, stop, match_close)
        if try_ops > 0:
            parts["try_ops"] = try_ops
        out.append([start_line, end_line, "return", parent, parts])
        return

    # General expression statement (possibly assignment or call)
    parts = {}
    eq_pos = -1
    lhs_end = -1
    k = start
    while k < stop:
        t = tokens[k].text
        if t in ("(", "[", "{"):
            k = _jump_delim(tokens, k, stop, match_close)
            continue
        if t == "=":
            if k > start and tokens[k - 1].text in ("<", ">"):
                prev_ch = tokens[k - 1].text
                if (
                    k - 2 > start
                    and tokens[k - 2].text == prev_ch
                    and tokens[k - 2].end_line == tokens[k - 1].line
                    and tokens[k - 2].end_col == tokens[k - 1].col
                    and tokens[k - 1].end_line == tokens[k].line
                    and tokens[k - 1].end_col == tokens[k].col
                ):
                    lhs_end = k - 2
                    eq_pos = k
                    break
                k += 1
                continue
            lhs_end = k
            eq_pos = k
            break
        if t in _ASSIGN_OPS:
            lhs_end = k
            eq_pos = k
            break
        k += 1

    if eq_pos > start and lhs_end > start:
        lhs = _snippet(tokens, lines, start, lhs_end, _MAX_LHS_LEN)
        if lhs:
            parts["lhs"] = lhs
        callee = _extract_call_name(tokens, eq_pos + 1, stop, match_close)
    else:
        callee = _extract_call_name(tokens, start, stop, match_close)

    if callee:
        parts["callee"] = callee
    txt = _snippet(tokens, lines, start, stop, _MAX_HEAD_LEN)
    if txt:
        parts["text"] = txt
    try_ops = _count_try_ops(tokens, start, stop, match_close)
    if try_ops > 0:
        parts["try_ops"] = try_ops

    out.append([start_line, end_line, "expr", parent, parts])


def extract_statements(
    tokens: list[Token],
    body_lbrace: int,
    body_rbrace: int,
    lines: list[str],
) -> list[list]:
    """Extract structured statement rows for a Rust function body.

    Returns rows of [start_line, end_line, kind, parent_idx, parts] in source order.
    """
    if (
        not tokens
        or body_lbrace < 0
        or body_rbrace >= len(tokens)
        or body_lbrace >= body_rbrace
        or tokens[body_lbrace].text != "{"
        or tokens[body_rbrace].text != "}"
    ):
        return []

    match_close = _build_match_map(tokens, body_lbrace, body_rbrace)
    out: list[list] = []

    def is_continuation_start(idx: int, end: int) -> bool:
        return idx < end and (
            tokens[idx].text in _CONTINUATION_PUNCTS
            or (tokens[idx].kind == "IDENT" and tokens[idx].text == "as")
        )

    def consume_trailing(stmt_idx: int, nxt: int, end: int) -> int:
        if not is_continuation_start(nxt, end):
            return nxt
        cont_start = nxt
        k = nxt
        while k < end:
            t = tokens[k].text
            if t in ("(", "[", "{"):
                k = _jump_delim(tokens, k, end, match_close)
            elif t == "::" and k + 1 < end and tokens[k + 1].text == "<":
                g = k + 2
                g_depth = 1
                while g < end and g_depth > 0:
                    gt = tokens[g].text
                    if gt == "<":
                        g_depth += 1
                    elif gt == ">":
                        g_depth -= 1
                    elif gt in ("(", "[", "{"):
                        g = _jump_delim(tokens, g, end, match_close)
                        continue
                    elif gt in (";", "}"):
                        break
                    g += 1
                k = g if g_depth == 0 else (k + 1)
            elif t == ";":
                k += 1
                break
            elif t == ",":
                break
            else:
                k += 1
        cont_stop = k - 1 if k > cont_start and tokens[k - 1].text == ";" else k
        if cont_stop > cont_start:
            out[stmt_idx][1] = max(out[stmt_idx][1], tokens[k - 1].end_line)
            try_start = cont_start - 1 if cont_start > 0 else cont_start
            extra_try = _count_try_ops(tokens, try_start, cont_stop, match_close)
            if extra_try > 0:
                out[stmt_idx][4]["try_ops"] = out[stmt_idx][4].get("try_ops", 0) + extra_try
        return k

    def parse_if(
        i: int,
        end: int,
        parent: int | None,
        depth: int,
        consume_tail: bool = True,
    ) -> int:
        if depth > _MAX_DEPTH:
            return _skip_inline_if_chain(tokens, i, end, match_close)
        lbrace = _find_cond_lbrace(tokens, i + 1, end, match_close)
        if lbrace is None:
            stmt_end = _scan_simple_stmt_end(tokens, i, end, match_close)
            _emit_simple_expr(tokens, lines, i, stmt_end, end, parent, False, match_close, out)
            return max(stmt_end, i + 1)
        rbrace = match_close.get(lbrace)
        if rbrace is None or rbrace >= end:
            return lbrace + 1

        start_line = tokens[i].line
        end_line = max(start_line, tokens[rbrace].end_line)
        head = _snippet(tokens, lines, i, lbrace, _MAX_HEAD_LEN)
        parts: dict = {"head": head or "if"}
        try_ops = _count_try_ops(tokens, i + 1, lbrace, match_close)
        if try_ops > 0:
            parts["try_ops"] = try_ops

        if_idx = len(out)
        out.append([start_line, end_line, "if", parent, parts])
        walk_block(lbrace + 1, rbrace, if_idx, depth + 1, False)

        nxt = rbrace + 1
        if nxt < end and tokens[nxt].kind == "IDENT" and tokens[nxt].text == "else":
            else_line = tokens[nxt].line
            ej = nxt + 1
            if ej < end and tokens[ej].kind == "IDENT" and tokens[ej].text == "if":
                else_idx = len(out)
                out.append([else_line, else_line, "else", if_idx, {"elseif": True}])
                nxt = parse_if(ej, end, else_idx, depth + 1, consume_tail=False)
                if len(out) > else_idx + 1:
                    out[else_idx][1] = max(out[else_idx][1], out[else_idx + 1][1])
                out[if_idx][1] = max(out[if_idx][1], out[else_idx][1])
            elif ej < end and tokens[ej].text == "{":
                ec = match_close.get(ej)
                if ec is not None and ec < end:
                    else_end = max(else_line, tokens[ec].end_line)
                    else_idx = len(out)
                    out.append([else_line, else_end, "else", if_idx, {"elseif": False}])
                    walk_block(ej + 1, ec, else_idx, depth + 1, False)
                    out[if_idx][1] = max(out[if_idx][1], else_end)
                    nxt = ec + 1
                else:
                    nxt = ej + 1
        if consume_tail:
            nxt = consume_trailing(if_idx, nxt, end)
        return nxt

    def parse_let(i: int, end: int, parent: int | None, depth: int) -> int:
        # Scan pattern up to top-level '=' or ';'
        eq_pos = -1
        lhs_end = -1
        k = i + 1
        while k < end:
            t = tokens[k].text
            if t in ("(", "[", "{"):
                k = _jump_delim(tokens, k, end, match_close)
                continue
            if t == ":" and lhs_end == -1:
                lhs_end = k
                k += 1
                continue
            if t == "=":
                eq_pos = k
                if lhs_end == -1:
                    lhs_end = k
                break
            if t == ";":
                if lhs_end == -1:
                    lhs_end = k
                stmt_end = k + 1
                start_line = tokens[i].line
                end_line = max(start_line, tokens[k].end_line)
                parts: dict = {"head": _snippet(tokens, lines, i, k, _MAX_HEAD_LEN)}
                lhs = _snippet(tokens, lines, i + 1, lhs_end, _MAX_LHS_LEN)
                if lhs:
                    parts["lhs"] = lhs
                out.append([start_line, end_line, "decl", parent, parts])
                return stmt_end
            k += 1

        if eq_pos == -1:
            # Malformed let without '=' or ';'
            stmt_end = _scan_simple_stmt_end(tokens, i, end, match_close)
            start_line = tokens[i].line
            end_line = max(start_line, tokens[min(stmt_end - 1, end - 1)].end_line)
            stop = stmt_end - 1 if stmt_end > i and tokens[stmt_end - 1].text == ";" else stmt_end
            parts = {"head": _snippet(tokens, lines, i, stop, _MAX_HEAD_LEN)}
            out.append([start_line, end_line, "decl", parent, parts])
            return max(stmt_end, i + 1)

        # Scan RHS looking for top-level `else { diverge }` (skipping inline `if ... else ...`)
        else_pos = -1
        k = eq_pos + 1
        stmt_end = end
        while k < end:
            t = tokens[k].text
            if t in ("(", "[", "{"):
                k = _jump_delim(tokens, k, end, match_close)
                continue
            if tokens[k].kind == "IDENT" and t == "if":
                k = _skip_inline_if_chain(tokens, k, end, match_close)
                continue
            if (
                tokens[k].kind == "IDENT"
                and t == "else"
                and k + 1 < end
                and tokens[k + 1].text == "{"
            ):
                else_pos = k
                break
            if t == ";":
                stmt_end = k + 1
                break
            k += 1

        if else_pos != -1:
            div_lbrace = else_pos + 1
            div_rbrace = match_close.get(div_lbrace)
            if div_rbrace is not None and div_rbrace < end:
                nxt = div_rbrace + 1
                if nxt < end and tokens[nxt].text == ";":
                    nxt += 1
                start_line = tokens[i].line
                end_line = max(start_line, tokens[nxt - 1].end_line)
                pat = _snippet(tokens, lines, i + 1, lhs_end, 60)
                head = f"let {pat} else"[:_MAX_HEAD_LEN] if pat else "let else"
                parts = {"head": head}
                try_ops = _count_try_ops(tokens, eq_pos + 1, else_pos, match_close)
                if try_ops > 0:
                    parts["try_ops"] = try_ops
                guard_idx = len(out)
                out.append([start_line, end_line, "if", parent, parts])
                walk_block(div_lbrace + 1, div_rbrace, guard_idx, depth + 1, False)
                return nxt
            return div_lbrace + 1

        # Normal let binding
        stop = stmt_end - 1 if stmt_end > i and tokens[stmt_end - 1].text == ";" else stmt_end
        start_line = tokens[i].line
        end_line = max(start_line, tokens[min(stmt_end - 1, end - 1)].end_line)
        parts = {"head": _snippet(tokens, lines, i, stop, _MAX_HEAD_LEN)}
        lhs = _snippet(tokens, lines, i + 1, lhs_end, _MAX_LHS_LEN)
        if lhs:
            parts["lhs"] = lhs
        callee = _extract_call_name(tokens, eq_pos + 1, stop, match_close)
        if callee:
            parts["callee"] = callee
        try_ops = _count_try_ops(tokens, eq_pos + 1, stop, match_close)
        if try_ops > 0:
            parts["try_ops"] = try_ops
        out.append([start_line, end_line, "decl", parent, parts])
        return max(stmt_end, i + 1)

    def parse_match(i: int, end: int, parent: int | None, depth: int) -> int:
        lbrace = _find_match_lbrace(tokens, i + 1, end, match_close)
        if lbrace is None:
            stmt_end = _scan_simple_stmt_end(tokens, i, end, match_close)
            _emit_simple_expr(tokens, lines, i, stmt_end, end, parent, False, match_close, out)
            return max(stmt_end, i + 1)
        rbrace = match_close.get(lbrace)
        if rbrace is None or rbrace >= end:
            return lbrace + 1

        start_line = tokens[i].line
        end_line = max(start_line, tokens[rbrace].end_line)
        scrutinee = _snippet(tokens, lines, i + 1, lbrace, _MAX_HEAD_LEN - 6)
        parts: dict = {"head": f"match {scrutinee}"[:_MAX_HEAD_LEN] if scrutinee else "match"}
        try_ops = _count_try_ops(tokens, i + 1, lbrace, match_close)
        if try_ops > 0:
            parts["try_ops"] = try_ops

        sw_idx = len(out)
        out.append([start_line, end_line, "switch", parent, parts])

        if depth < _MAX_DEPTH:
            k = lbrace + 1
            while k < rbrace:
                k = _skip_attrs(tokens, k, rbrace, match_close)
                while k < rbrace and tokens[k].text == ",":
                    k += 1
                if k >= rbrace:
                    break

                arm_start = k
                arrow = -1
                p = k
                while p < rbrace:
                    pt = tokens[p].text
                    if pt in ("(", "[", "{"):
                        p = _jump_delim(tokens, p, rbrace, match_close)
                    elif pt == "=>":
                        arrow = p
                        break
                    else:
                        p += 1
                if arrow == -1:
                    break

                label = _snippet(tokens, lines, arm_start, arrow, _MAX_HEAD_LEN)
                case_parts: dict = {"head": label or "case"}
                guard_try = _count_try_ops(tokens, arm_start, arrow, match_close)
                if guard_try > 0:
                    case_parts["try_ops"] = guard_try

                case_start_line = tokens[arm_start].line
                case_end_line = max(case_start_line, tokens[arrow].end_line)
                case_idx = len(out)
                out.append([case_start_line, case_end_line, "case", sw_idx, case_parts])

                body_i = arrow + 1
                if body_i >= rbrace:
                    break

                # Braced arm: `{ ... }` (unless followed by postfix/binary continuation)
                if tokens[body_i].text == "{":
                    arm_close = match_close.get(body_i)
                    if arm_close is not None and arm_close < rbrace:
                        after = arm_close + 1
                        is_cont = after < rbrace and (
                            tokens[after].text in _CONTINUATION_PUNCTS
                            or (tokens[after].kind == "IDENT" and tokens[after].text == "as")
                        )
                        if not is_cont:
                            out[case_idx][1] = max(out[case_idx][1], tokens[arm_close].end_line)
                            walk_block(body_i + 1, arm_close, case_idx, depth + 1, False)
                            k = after + 1 if (after < rbrace and tokens[after].text == ",") else after
                            continue

                # Nested control-flow or flattenable block as match arm body
                arm_tok = tokens[body_i]
                is_ctrl_arm = (
                    (arm_tok.kind == "IDENT" and arm_tok.text in ("if", "match", "for", "while", "loop"))
                    or (
                        arm_tok.kind == "LIFETIME"
                        and body_i + 2 < rbrace
                        and tokens[body_i + 1].text == ":"
                        and (
                            tokens[body_i + 2].text == "{"
                            or (
                                tokens[body_i + 2].kind == "IDENT"
                                and tokens[body_i + 2].text in ("for", "while", "loop")
                            )
                        )
                    )
                    or _detect_flattenable_block(tokens, body_i, rbrace, match_close) is not None
                )
                if is_ctrl_arm:
                    before = len(out)
                    nxt = parse_one(body_i, rbrace, case_idx, depth + 1, False)
                    if nxt < rbrace and (
                        tokens[nxt].text in _CONTINUATION_PUNCTS
                        or (tokens[nxt].kind == "IDENT" and tokens[nxt].text == "as")
                    ):
                        while nxt < rbrace:
                            nt = tokens[nxt].text
                            if nt in ("(", "[", "{"):
                                nxt = _jump_delim(tokens, nxt, rbrace, match_close)
                            elif nt == ",":
                                break
                            else:
                                nxt += 1
                    if len(out) > before:
                        out[case_idx][1] = max(out[case_idx][1], out[-1][1])
                    elif nxt > body_i:
                        out[case_idx][1] = max(out[case_idx][1], tokens[nxt - 1].end_line)
                    if nxt < rbrace and tokens[nxt].text == ",":
                        nxt += 1
                    k = max(nxt, body_i + 1)
                    continue

                # Unbraced single-expression arm terminated by top-level ',' or '}'
                arm_end = body_i
                while arm_end < rbrace:
                    at = tokens[arm_end].text
                    if at in ("(", "[", "{"):
                        arm_end = _jump_delim(tokens, arm_end, rbrace, match_close)
                    elif at == ",":
                        break
                    else:
                        arm_end += 1

                if arm_end > body_i:
                    _emit_simple_expr(
                        tokens,
                        lines,
                        body_i,
                        arm_end,
                        rbrace,
                        case_idx,
                        False,
                        match_close,
                        out,
                    )
                    out[case_idx][1] = max(out[case_idx][1], tokens[arm_end - 1].end_line)
                k = arm_end + 1 if (arm_end < rbrace and tokens[arm_end].text == ",") else arm_end

        return consume_trailing(sw_idx, rbrace + 1, end)

    def parse_loop_stmt(
        i: int,
        kw_i: int,
        end: int,
        parent: int | None,
        depth: int,
        label_prefix: str = "",
    ) -> int:
        kw = tokens[kw_i].text
        if kw == "for":
            lbrace = _find_for_lbrace(tokens, kw_i + 1, end, match_close)
            kind = "for"
        elif kw == "while":
            lbrace = _find_cond_lbrace(tokens, kw_i + 1, end, match_close)
            kind = "while"
        else:
            # loop { ... }
            lbrace = kw_i + 1 if (kw_i + 1 < end and tokens[kw_i + 1].text == "{") else None
            kind = "while"

        if lbrace is None:
            stmt_end = _scan_simple_stmt_end(tokens, i, end, match_close)
            _emit_simple_expr(tokens, lines, i, stmt_end, end, parent, False, match_close, out)
            return max(stmt_end, i + 1)
        rbrace = match_close.get(lbrace)
        if rbrace is None or rbrace >= end:
            return lbrace + 1

        start_line = tokens[i].line
        end_line = max(start_line, tokens[rbrace].end_line)
        if kw == "loop":
            head = f"{label_prefix}loop" if label_prefix else "loop"
        else:
            raw_head = _snippet(tokens, lines, kw_i, lbrace, _MAX_HEAD_LEN)
            head = f"{label_prefix}{raw_head}"[:_MAX_HEAD_LEN] if label_prefix else raw_head
        parts: dict = {"head": head or kw}
        if kw != "loop":
            try_ops = _count_try_ops(tokens, kw_i + 1, lbrace, match_close)
            if try_ops > 0:
                parts["try_ops"] = try_ops

        loop_idx = len(out)
        out.append([start_line, end_line, kind, parent, parts])
        walk_block(lbrace + 1, rbrace, loop_idx, depth + 1, False)
        return consume_trailing(loop_idx, rbrace + 1, end)

    def parse_one(
        i: int,
        end: int,
        parent: int | None,
        depth: int,
        is_tail_block: bool,
    ) -> int:
        if i >= end or depth > _MAX_DEPTH:
            return end

        i = _skip_attrs(tokens, i, end, match_close)
        if i >= end:
            return end

        t = tokens[i]
        if t.text == ";":
            return i + 1

        # Skip inner item declarations without descending into their bodies
        item_kind = _detect_inner_item(tokens, i, end, match_close)
        if item_kind is not None:
            nxt = _skip_inner_item(tokens, i, end, item_kind, match_close)
            return max(nxt, i + 1)

        # Labeled loop (`'a: for/while/loop`)
        if (
            t.kind == "LIFETIME"
            and i + 2 < end
            and tokens[i + 1].text == ":"
            and tokens[i + 2].kind == "IDENT"
            and tokens[i + 2].text in ("for", "while", "loop")
        ):
            return parse_loop_stmt(i, i + 2, end, parent, depth, f"{t.text}: ")

        # Flattenable block (`{ ... }`, `unsafe { ... }`, `async [move] { ... }`, `const { ... }`, `'a: { ... }`)
        blk = _detect_flattenable_block(tokens, i, end, match_close)
        if blk is not None:
            lbrace, rbrace = blk
            nxt = rbrace + 1
            has_semi = nxt < end and tokens[nxt].text == ";"
            if has_semi:
                nxt += 1
            tail_here = is_tail_block and not has_semi and nxt == end
            walk_block(lbrace + 1, rbrace, parent, depth + 1, tail_here)
            return nxt

        if t.kind == "IDENT":
            if t.text == "if":
                return parse_if(i, end, parent, depth)
            if t.text == "match":
                return parse_match(i, end, parent, depth)
            if t.text in ("for", "while", "loop"):
                return parse_loop_stmt(i, i, end, parent, depth)
            if t.text == "let":
                return parse_let(i, end, parent, depth)

        # Simple statement or depth-0 implicit tail expression
        stmt_end = _scan_simple_stmt_end(tokens, i, end, match_close)
        _emit_simple_expr(
            tokens,
            lines,
            i,
            stmt_end,
            end,
            parent,
            is_tail_block,
            match_close,
            out,
        )
        return max(stmt_end, i + 1)

    def walk_block(
        start: int,
        end: int,
        parent: int | None,
        depth: int,
        is_tail_block: bool,
    ) -> None:
        if depth > _MAX_DEPTH or start >= end:
            return
        i = start
        while i < end:
            nxt = parse_one(i, end, parent, depth, is_tail_block)
            if nxt <= i:
                i += 1
            else:
                i = nxt

    walk_block(body_lbrace + 1, body_rbrace, None, 0, True)
    return out
