"""Single-pass Rust lexer and token-stream helpers."""

from __future__ import annotations

from typing import NamedTuple

_TWO_CHAR_PUNCTS = frozenset({
    "::",
    "->",
    "=>",
    "..",
    "!=",
    "==",
    "&&",
    "||",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
})

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OCT_DIGITS = frozenset("01234567")
_BIN_DIGITS = frozenset("01")
_DEC_DIGITS = frozenset("0123456789")


class Token(NamedTuple):
    kind: str  # "IDENT", "LIFETIME", "STRING", "CHAR", "NUMBER", "PUNCT"
    text: str
    line: int
    col: int
    end_line: int
    end_col: int


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch.isalpha()


def _is_ident_continue(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def tokenize(text: str) -> list[Token]:
    """Tokenize Rust source text in a single O(n) pass. Fail-soft on malformed input."""
    tokens: list[Token] = []
    n = len(text)
    i = 0
    line = 1
    col = 1

    while i < n:
        c = text[i]

        # Whitespace
        if c.isspace():
            if c == "\n":
                line += 1
                col = 1
            else:
                col += 1
            i += 1
            continue

        # Comments: // and nested /* ... */
        if c == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                col += 2
                while i < n and text[i] != "\n":
                    i += 1
                    col += 1
                continue
            if nxt == "*":
                i += 2
                col += 2
                depth = 1
                while i < n and depth > 0:
                    ch = text[i]
                    if ch == "/" and i + 1 < n and text[i + 1] == "*":
                        depth += 1
                        i += 2
                        col += 2
                    elif ch == "*" and i + 1 < n and text[i + 1] == "/":
                        depth -= 1
                        i += 2
                        col += 2
                    elif ch == "\n":
                        line += 1
                        col = 1
                        i += 1
                    else:
                        col += 1
                        i += 1
                continue

        start_i = i
        start_line = line
        start_col = col

        # Raw strings: r"...", r#"..."#, br"...", br#"..."#, cr"...", cr#"..."#
        # Checked BEFORE raw identifiers so r#"foo"# is always a STRING.
        if c == "r" or (c in ("b", "c") and i + 1 < n and text[i + 1] == "r"):
            prefix_len = 1 if c == "r" else 2
            j = i + prefix_len
            while j < n and text[j] == "#":
                j += 1
            if j < n and text[j] == '"':
                hashes = j - (i + prefix_len)
                j += 1  # past opening '"'
                col += j - i
                i = j
                while i < n:
                    ch = text[i]
                    if ch == '"':
                        if hashes == 0:
                            i += 1
                            col += 1
                            break
                        if i + hashes < n and text[i + 1 : i + 1 + hashes] == "#" * hashes:
                            i += 1 + hashes
                            col += 1 + hashes
                            break
                        i += 1
                        col += 1
                    elif ch == "\n":
                        line += 1
                        col = 1
                        i += 1
                    else:
                        col += 1
                        i += 1
                tokens.append(Token("STRING", text[start_i:i], start_line, start_col, line, col))
                continue

        # Byte / C normal strings: b"...", c"..."
        if c in ("b", "c") and i + 1 < n and text[i + 1] == '"':
            i += 2
            col += 2
            while i < n:
                ch = text[i]
                if ch == "\\":
                    i += 1
                    col += 1
                    if i < n:
                        if text[i] == "\n":
                            line += 1
                            col = 1
                        else:
                            col += 1
                        i += 1
                elif ch == '"':
                    i += 1
                    col += 1
                    break
                elif ch == "\n":
                    line += 1
                    col = 1
                    i += 1
                else:
                    col += 1
                    i += 1
            tokens.append(Token("STRING", text[start_i:i], start_line, start_col, line, col))
            continue

        # Byte char literal: b'...'
        if c == "b" and i + 1 < n and text[i + 1] == "'":
            i += 2
            col += 2
            while i < n:
                ch = text[i]
                if ch == "\\":
                    i += 1
                    col += 1
                    if i < n and text[i] != "\n":
                        i += 1
                        col += 1
                elif ch == "'":
                    i += 1
                    col += 1
                    break
                elif ch == "\n":
                    break
                else:
                    i += 1
                    col += 1
            tokens.append(Token("CHAR", text[start_i:i], start_line, start_col, line, col))
            continue

        # Normal string literal: "..."
        if c == '"':
            i += 1
            col += 1
            while i < n:
                ch = text[i]
                if ch == "\\":
                    i += 1
                    col += 1
                    if i < n:
                        if text[i] == "\n":
                            line += 1
                            col = 1
                        else:
                            col += 1
                        i += 1
                elif ch == '"':
                    i += 1
                    col += 1
                    break
                elif ch == "\n":
                    line += 1
                    col = 1
                    i += 1
                else:
                    col += 1
                    i += 1
            tokens.append(Token("STRING", text[start_i:i], start_line, start_col, line, col))
            continue

        # Raw identifier: r#<ident>
        if c == "r" and i + 2 < n and text[i + 1] == "#" and _is_ident_start(text[i + 2]):
            i += 3
            col += 3
            while i < n and _is_ident_continue(text[i]):
                i += 1
                col += 1
            tokens.append(Token("IDENT", text[start_i:i], start_line, start_col, line, col))
            continue

        # Char literal vs lifetime / loop label: '...' vs 'ident
        if c == "'":
            # Escaped char literal: '\n', '\'', '\x7f', '\u{1F600}'
            if i + 1 < n and text[i + 1] == "\\":
                i += 2
                col += 2
                if i < n and text[i] != "\n":
                    i += 1
                    col += 1
                while i < n and text[i] != "'" and text[i] != "\n":
                    if text[i] == "\\" and i + 1 < n and text[i + 1] != "\n":
                        i += 2
                        col += 2
                    else:
                        i += 1
                        col += 1
                if i < n and text[i] == "'":
                    i += 1
                    col += 1
                tokens.append(Token("CHAR", text[start_i:i], start_line, start_col, line, col))
                continue

            # Single-character literal: 'x' (checked before lifetime so 'a' is CHAR, 'a is LIFETIME)
            if (
                i + 2 < n
                and text[i + 1] not in ("'", "\n", "\r")
                and text[i + 2] == "'"
            ):
                i += 3
                col += 3
                tokens.append(Token("CHAR", text[start_i:i], start_line, start_col, line, col))
                continue

            # Raw lifetime: 'r#<ident>
            if (
                i + 3 < n
                and text[i + 1] == "r"
                and text[i + 2] == "#"
                and _is_ident_start(text[i + 3])
            ):
                i += 4
                col += 4
                while i < n and _is_ident_continue(text[i]):
                    i += 1
                    col += 1
                tokens.append(Token("LIFETIME", text[start_i:i], start_line, start_col, line, col))
                continue

            # Standard lifetime / loop label: 'a, 'static, '_
            if i + 1 < n and _is_ident_start(text[i + 1]):
                i += 2
                col += 2
                while i < n and _is_ident_continue(text[i]):
                    i += 1
                    col += 1
                tokens.append(Token("LIFETIME", text[start_i:i], start_line, start_col, line, col))
                continue

            # Unclosed or malformed char quote (fail-soft)
            i += 1
            col += 1
            tokens.append(Token("PUNCT", "'", start_line, start_col, line, col))
            continue

        # Identifier
        if _is_ident_start(c):
            i += 1
            col += 1
            while i < n and _is_ident_continue(text[i]):
                i += 1
                col += 1
            tokens.append(Token("IDENT", text[start_i:i], start_line, start_col, line, col))
            continue

        # Number literal
        if c in _DEC_DIGITS:
            if c == "0" and i + 1 < n and text[i + 1] in "xXbBoO":
                radix = text[i + 1].lower()
                digits = _HEX_DIGITS if radix == "x" else (_BIN_DIGITS if radix == "b" else _OCT_DIGITS)
                i += 2
                col += 2
                while i < n and (text[i] in digits or text[i] == "_"):
                    i += 1
                    col += 1
                if i < n and _is_ident_start(text[i]):
                    while i < n and _is_ident_continue(text[i]):
                        i += 1
                        col += 1
            else:
                i += 1
                col += 1
                while i < n and (text[i] in _DEC_DIGITS or text[i] == "_"):
                    i += 1
                    col += 1
                # Fractional part: only consume '.' if immediately followed by a digit
                # (keeps 0..10 as NUMBER + PUNCT("..") and 0.abs() as NUMBER + PUNCT(".")).
                if i + 1 < n and text[i] == "." and text[i + 1] in _DEC_DIGITS:
                    i += 2
                    col += 2
                    while i < n and (text[i] in _DEC_DIGITS or text[i] == "_"):
                        i += 1
                        col += 1
                # Exponent: e/E with optional +/- and digits
                if i < n and text[i] in "eE":
                    j = i + 1
                    if j < n and text[j] in "+-":
                        j += 1
                    if j < n and (text[j] in _DEC_DIGITS or text[j] == "_"):
                        while j < n and (text[j] in _DEC_DIGITS or text[j] == "_"):
                            j += 1
                        col += j - i
                        i = j
                # Type suffix (e.g. u32, usize, f64)
                if i < n and _is_ident_start(text[i]):
                    while i < n and _is_ident_continue(text[i]):
                        i += 1
                        col += 1
            tokens.append(Token("NUMBER", text[start_i:i], start_line, start_col, line, col))
            continue

        # Punctuation: '<' and '>' are ALWAYS single-char tokens.
        if c == "." and i + 2 < n and text[i : i + 3] == "..=":
            i += 3
            col += 3
            tokens.append(Token("PUNCT", "..=", start_line, start_col, line, col))
            continue

        if i + 1 < n and text[i : i + 2] in _TWO_CHAR_PUNCTS:
            tok_text = text[i : i + 2]
            i += 2
            col += 2
            tokens.append(Token("PUNCT", tok_text, start_line, start_col, line, col))
            continue

        i += 1
        col += 1
        tokens.append(Token("PUNCT", c, start_line, start_col, line, col))

    return tokens


def strip_raw(ident: str) -> str:
    """Remove the Rust raw-identifier prefix 'r#' if present."""
    return ident.removeprefix("r#")


def find_matching(
    tokens: list[Token],
    idx: int,
    open_ch: str,
    close_ch: str,
    end: int | None = None,
) -> int | None:
    """Return the index of the matching close_ch for tokens[idx] == open_ch, or None."""
    limit = len(tokens) if end is None else min(end, len(tokens))
    if idx < 0 or idx >= limit or tokens[idx].text != open_ch:
        return None

    if open_ch == "<" and close_ch == ">":
        depth = 0
        paren_depth = 0
        bracket_depth = 0
        for i in range(idx, limit):
            t = tokens[i].text
            if t == "<":
                depth += 1
            elif t == ">":
                depth -= 1
                if depth == 0:
                    return i
            elif t == "(":
                paren_depth += 1
            elif t == ")":
                if paren_depth == 0:
                    return None
                paren_depth -= 1
            elif t == "[":
                bracket_depth += 1
            elif t == "]":
                if bracket_depth == 0:
                    return None
                bracket_depth -= 1
            elif paren_depth == 0 and bracket_depth == 0 and t in (";", "{", "}", "=>"):
                return None
        return None

    depth = 0
    for i in range(idx, limit):
        t = tokens[i].text
        if t == open_ch:
            depth += 1
        elif t == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return None


def skip_generics(tokens: list[Token], idx: int, end: int | None = None) -> int:
    """If tokens[idx] is '<', advance past its matching '>'; otherwise return idx."""
    limit = len(tokens) if end is None else min(end, len(tokens))
    if idx < limit and tokens[idx].text == "<":
        close = find_matching(tokens, idx, "<", ">", limit)
        if close is not None:
            return close + 1
    return idx


def skip_where_clause(
    tokens: list[Token],
    idx: int,
    end: int | None = None,
    stop: tuple[str, ...] = ("{", ";"),
) -> int:
    """If tokens[idx] is 'where', advance until a top-level token in stop."""
    limit = len(tokens) if end is None else min(end, len(tokens))
    if idx >= limit or tokens[idx].kind != "IDENT" or tokens[idx].text != "where":
        return idx

    i = idx + 1
    while i < limit:
        t = tokens[i].text
        if t in stop:
            return i
        if t == "(":
            close = find_matching(tokens, i, "(", ")", limit)
            i = (close + 1) if close is not None else (i + 1)
        elif t == "[":
            close = find_matching(tokens, i, "[", "]", limit)
            i = (close + 1) if close is not None else (i + 1)
        elif t == "{":
            close = find_matching(tokens, i, "{", "}", limit)
            i = (close + 1) if close is not None else (i + 1)
        elif t == "<":
            close = find_matching(tokens, i, "<", ">", limit)
            i = (close + 1) if close is not None else (i + 1)
        else:
            i += 1
    return limit


def parse_attr_span(
    tokens: list[Token],
    idx: int,
    end: int | None = None,
) -> tuple[int, bool] | None:
    """Parse an outer (#[...]) or inner (#![...]) attribute starting at idx.

    Returns (next_idx, is_inner) or None if idx does not start a valid attribute.
    """
    limit = len(tokens) if end is None else min(end, len(tokens))
    if idx < 0 or idx >= limit or tokens[idx].text != "#":
        return None
    if idx + 1 < limit and tokens[idx + 1].text == "[":
        close = find_matching(tokens, idx + 1, "[", "]", limit)
        if close is not None:
            return (close + 1, False)
        return None
    if idx + 2 < limit and tokens[idx + 1].text == "!" and tokens[idx + 2].text == "[":
        close = find_matching(tokens, idx + 2, "[", "]", limit)
        if close is not None:
            return (close + 1, True)
        return None
    return None


def split_top_level(
    tokens: list[Token],
    start: int,
    end: int,
    sep: str = ",",
) -> list[tuple[int, int]]:
    """Split tokens[start:end] by top-level sep, respecting (), [], and {}."""
    if start >= end:
        return []
    parts: list[tuple[int, int]] = []
    seg_start = start
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0

    for i in range(start, end):
        t = tokens[i].text
        if t == "(":
            depth_paren += 1
        elif t == ")":
            if depth_paren > 0:
                depth_paren -= 1
        elif t == "[":
            depth_bracket += 1
        elif t == "]":
            if depth_bracket > 0:
                depth_bracket -= 1
        elif t == "{":
            depth_brace += 1
        elif t == "}":
            if depth_brace > 0:
                depth_brace -= 1
        elif depth_paren == 0 and depth_bracket == 0 and depth_brace == 0 and t == sep:
            parts.append((seg_start, i))
            seg_start = i + 1

    if seg_start < end:
        parts.append((seg_start, end))
    return parts


def unquote_string(tok_text: str) -> str | None:
    """Decode a Rust string literal token to its Python string content."""
    if not tok_text:
        return None

    # Raw string: r, br, cr followed by 0+ '#' and '"'
    prefix_len = 0
    if tok_text.startswith(("br", "cr")):
        prefix_len = 2
    elif tok_text.startswith("r"):
        prefix_len = 1

    if prefix_len:
        j = prefix_len
        while j < len(tok_text) and tok_text[j] == "#":
            j += 1
        if j < len(tok_text) and tok_text[j] == '"':
            hashes = j - prefix_len
            suffix = '"' + ("#" * hashes)
            if len(tok_text) >= j + 1 + len(suffix) and tok_text.endswith(suffix):
                return tok_text[j + 1 : len(tok_text) - len(suffix)]
            return None

    # Normal / byte / C string: "...", b"...", c"..."
    start = 0
    if tok_text.startswith(('b"', 'c"')):
        start = 1
    if start >= len(tok_text) or tok_text[start] != '"' or not tok_text.endswith('"'):
        return None
    if len(tok_text) < start + 2:
        return None

    body = tok_text[start + 1 : -1]
    out: list[str] = []
    i = 0
    m = len(body)
    while i < m:
        ch = body[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= m:
            break
        esc = body[i]
        if esc == "n":
            out.append("\n")
            i += 1
        elif esc == "r":
            out.append("\r")
            i += 1
        elif esc == "t":
            out.append("\t")
            i += 1
        elif esc == "0":
            out.append("\0")
            i += 1
        elif esc in ("\\", '"', "'"):
            out.append(esc)
            i += 1
        elif esc == "x" and i + 2 < m:
            hex_part = body[i + 1 : i + 3]
            try:
                out.append(chr(int(hex_part, 16)))
                i += 3
            except ValueError:
                out.append(esc)
                i += 1
        elif esc == "u" and i + 1 < m and body[i + 1] == "{":
            close_brace = body.find("}", i + 2)
            if close_brace != -1:
                hex_part = body[i + 2 : close_brace].replace("_", "")
                try:
                    out.append(chr(int(hex_part, 16)))
                    i = close_brace + 1
                    continue
                except ValueError:
                    pass
            out.append(esc)
            i += 1
        elif esc in ("\n", "\r"):
            # Line continuation: skip newline and following whitespace
            i += 1
            if esc == "\r" and i < m and body[i] == "\n":
                i += 1
            while i < m and body[i] in (" ", "\t"):
                i += 1
        else:
            out.append(esc)
            i += 1

    return "".join(out)


def _cfg_expr_implies_test(tokens: list[Token], start: int, end: int) -> bool:
    if start >= end:
        return False
    if end == start + 1:
        return tokens[start].kind == "IDENT" and tokens[start].text == "test"
    if (
        tokens[start].kind == "IDENT"
        and tokens[start].text == "all"
        and start + 1 < end
        and tokens[start + 1].text == "("
    ):
        close = find_matching(tokens, start + 1, "(", ")", end)
        if close == end - 1:
            parts = split_top_level(tokens, start + 2, close, ",")
            return any(_cfg_expr_implies_test(tokens, s, e) for s, e in parts)
    return False


def attr_is_cfg_test(tokens: list[Token], attr_start: int, attr_end: int) -> bool:
    """Return True iff attribute #[...] or #![...] is cfg(test) or cfg(all(..., test, ...))."""
    if attr_end - attr_start < 6:
        return False
    if tokens[attr_start].text != "#" or tokens[attr_end - 1].text != "]":
        return False
    if tokens[attr_start + 1].text == "[":
        inner_start = attr_start + 2
    elif (
        attr_end - attr_start >= 7
        and tokens[attr_start + 1].text == "!"
        and tokens[attr_start + 2].text == "["
    ):
        inner_start = attr_start + 3
    else:
        return False

    inner_end = attr_end - 1
    if (
        inner_start + 2 >= inner_end
        or tokens[inner_start].kind != "IDENT"
        or tokens[inner_start].text != "cfg"
        or tokens[inner_start + 1].text != "("
    ):
        return False

    close = find_matching(tokens, inner_start + 1, "(", ")", inner_end)
    if close != inner_end - 1:
        return False

    return _cfg_expr_implies_test(tokens, inner_start + 2, close)


def _extract_path_meta(tokens: list[Token], start: int, end: int, out: list[str]) -> None:
    if start >= end:
        return
    if (
        end - start == 3
        and tokens[start].kind == "IDENT"
        and tokens[start].text == "path"
        and tokens[start + 1].text == "="
        and tokens[start + 2].kind == "STRING"
    ):
        val = unquote_string(tokens[start + 2].text)
        if val is not None:
            out.append(val)
        return

    if (
        tokens[start].kind == "IDENT"
        and tokens[start].text == "cfg_attr"
        and start + 1 < end
        and tokens[start + 1].text == "("
    ):
        close = find_matching(tokens, start + 1, "(", ")", end)
        if close == end - 1:
            parts = split_top_level(tokens, start + 2, close, ",")
            for s, e in parts[1:]:
                _extract_path_meta(tokens, s, e, out)


def attr_path_values(tokens: list[Token], attr_start: int, attr_end: int) -> list[str]:
    """Extract string values from #[path = "..."] and #[cfg_attr(..., path = "...")]."""
    if attr_end - attr_start < 4:
        return []
    if tokens[attr_start].text != "#" or tokens[attr_end - 1].text != "]":
        return []
    if tokens[attr_start + 1].text == "[":
        inner_start = attr_start + 2
    else:
        return []

    out: list[str] = []
    _extract_path_meta(tokens, inner_start, attr_end - 1, out)
    return out


def iter_macro_body_slices(tokens: list[Token], start: int, end: int) -> list[tuple[int, int]]:
    """Return candidate item-bearing token slices inside a macro invocation body.

    Recognizes the conditional-compilation wrapper pattern:
        if #[cfg(...)] { ... } else if #[cfg(...)] { ... } else { ... }
    and yields each branch's inner brace slice. Otherwise yields [(start, end)].
    """
    if start >= end:
        return []

    # Check if body starts with `if #[...] {`
    if not (
        tokens[start].kind == "IDENT"
        and tokens[start].text == "if"
        and start + 1 < end
        and tokens[start + 1].text == "#"
    ):
        return [(start, end)]

    first_attr = parse_attr_span(tokens, start + 1, end)
    if first_attr is None:
        return [(start, end)]
    after_first, is_inner = first_attr
    if is_inner or after_first >= end or tokens[after_first].text != "{":
        return [(start, end)]

    branches: list[tuple[int, int]] = []
    cur = start
    while cur < end:
        if not (tokens[cur].kind == "IDENT" and tokens[cur].text == "if"):
            break
        attr = parse_attr_span(tokens, cur + 1, end)
        if attr is None:
            break
        after_attr, inner_flag = attr
        if inner_flag or after_attr >= end or tokens[after_attr].text != "{":
            break
        close = find_matching(tokens, after_attr, "{", "}", end)
        if close is None:
            break
        branches.append((after_attr + 1, close))
        cur = close + 1

        # Consume chained `else if #[...] { ... }` and trailing `else { ... }`
        while cur < end and tokens[cur].kind == "IDENT" and tokens[cur].text == "else":
            cur += 1
            if cur < end and tokens[cur].kind == "IDENT" and tokens[cur].text == "if":
                attr = parse_attr_span(tokens, cur + 1, end)
                if attr is None:
                    cur = end
                    break
                after_attr, inner_flag = attr
                if inner_flag or after_attr >= end or tokens[after_attr].text != "{":
                    cur = end
                    break
                close = find_matching(tokens, after_attr, "{", "}", end)
                if close is None:
                    cur = end
                    break
                branches.append((after_attr + 1, close))
                cur = close + 1
            elif cur < end and tokens[cur].text == "{":
                close = find_matching(tokens, cur, "{", "}", end)
                if close is None:
                    cur = end
                    break
                branches.append((cur + 1, close))
                cur = close + 1
                break
            else:
                cur = end
                break

    return branches if branches else [(start, end)]
