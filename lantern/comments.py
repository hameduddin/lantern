"""Comments by file type: one table (lantern/data/comments.toml) that every reader of comments uses.

The table gives each type its files (extensions, exact names, indexer languages, #! interpreters) and its
comment forms (see the head of the data file). A file whose type is not in the table, or whose extension
several types claim and neither the indexer's language nor the #! line decides, gets no comment handling.
lantern.toml adds or overrides types ([conventions.comments.<type>]) and labels ([conventions]
comment_labels); configure() applies them.
"""

import os
import re

try:
    import tomllib
except ModuleNotFoundError:  # Python before 3.11
    tomllib = None

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "comments.toml")
LICENCE = re.compile(r"(?i)copyright|\(c\)\s*\d{4}|licen[cs]e|spdx-license-identifier|all rights reserved")

TYPES, LABELS, DIRECTIVES = {}, {}, []
_BY_EXT, _BY_NAME, _BY_INTERP, _BY_LANG = {}, {}, {}, {}
_SEEN = {}  # path -> type decided with the file's language or first line


def _load_data():
    with open(DATA, "rb") as f:
        return tomllib.load(f)


def configure(overrides=None, labels=None):
    """The shipped table with lantern.toml's types (a type given there replaces the fields it names; a new type
    is added; an extension or name it lists moves to it) and labels (added, or meanings replaced)."""
    data = _load_data()
    TYPES.clear()
    TYPES.update({k: dict(v) for k, v in data["types"].items()})
    for k, v in (overrides or {}).items():
        TYPES[k] = dict(TYPES.get(k, {}), **v)
    LABELS.clear()
    LABELS.update(data.get("labels") or {})
    LABELS.update(labels or {})
    DIRECTIVES[:] = data.get("directives") or []
    for t in (_BY_EXT, _BY_NAME, _BY_INTERP, _BY_LANG, _SEEN):
        t.clear()
    for k in TYPES:
        for e in TYPES[k].get("extensions", []):
            _BY_EXT.setdefault(e, set()).add(k)
        for n in TYPES[k].get("names", []):
            _BY_NAME.setdefault(n, set()).add(k)
        for i in TYPES[k].get("interpreters", []):
            _BY_INTERP.setdefault(i, k)
        for lang in TYPES[k].get("languages", []):
            _BY_LANG.setdefault(lang, set()).add(k)
    for k, v in (overrides or {}).items():  # what lantern.toml names is that type's alone
        for e in v.get("extensions", []):
            _BY_EXT[e] = {k}
        for n in v.get("names", []):
            _BY_NAME[n] = {k}


def _interpreter(first_line):
    m = re.match(r"#!\s*(\S+)(?:\s+(\S+))?", first_line or "")
    if not m:
        return None
    prog = os.path.basename(m.group(1))
    if prog == "env" and m.group(2):
        prog = os.path.basename(m.group(2))
    return re.sub(r"[\d.]+$", "", prog) or prog


def _candidates(base):
    if base in _BY_NAME:
        return _BY_NAME[base]
    parts = base.split(".")
    for i in range(1, len(parts)):  # the longest extension first (blade.php before php)
        ext = ".".join(parts[i:])
        found = _BY_EXT.get(ext) or _BY_EXT.get(ext.lower())
        if found:
            return found
    return set()


def type_of(path, language=None, first_line=None):
    """The comment type of a file, or None."""
    if path in _SEEN and language is None and first_line is None:
        return _SEEN[path]
    cands = _candidates(os.path.basename(path))
    t = None
    if len(cands) == 1:
        t = next(iter(cands))
    else:
        by_lang = cands & _BY_LANG.get(language, set()) if language else set()
        interp = _BY_INTERP.get(_interpreter(first_line))
        if len(by_lang) == 1:
            t = next(iter(by_lang))
        elif interp and (not cands or interp in cands):
            t = interp
    if language is not None or first_line is not None:
        _SEEN[path] = t
    return t


def register(path, language=None, text=None):
    """Decide a file's type once with its indexer language and first line; later calls by path reuse it."""
    return type_of(path, language, (text or "").split("\n", 1)[0])


def spec(path):
    t = type_of(path)
    return TYPES.get(t) or {} if t else {}


def _line_start(s, ln, sp):
    """The marker that makes the stripped line s a comment line (ln: the line as written), else None."""
    for m in sp.get("line", []) + sp.get("line_start", []):
        if s.startswith(m) or (m.endswith(" ") and s == m.rstrip()):
            return m
    for m in sp.get("line_col1", []):
        if ln.startswith(m):
            return m
    return None


def _blocks(sp):
    return [(a, b, False) for a, b in sp.get("block", [])] + [(a, b, True) for a, b in sp.get("block_own_line", [])]


def _walk(rest, opener, close, depth, nest):
    """Follow a block comment through text: (depth left open, text after the comment closes)."""
    while rest and depth:
        i, j = rest.find(close), rest.find(opener) if nest else -1
        if j >= 0 and (i < 0 or j < i):
            depth, rest = depth + 1, rest[j + len(opener):]
        elif i >= 0:
            depth, rest = depth - 1, rest[i + len(close):]
        else:
            rest = ""
    return depth, rest


_RS_RAW_STR = re.compile(r'(?:[bc])?r(#*)"')
_RS_CHAR = re.compile(r"b?'(?:\\(?:u\{[0-9A-Fa-f_]+\}|x[0-9A-Fa-f]{2}|.)|[^'\\])'")


def _scan_code_tail(text, str_state):
    """Advance multi-line string and block-comment state across a nesting-c-like code fragment.
    Returns (str_state, block_depth) left open at end of text."""
    i, n = 0, len(text)
    depth = 0
    while i < n:
        if str_state is not None:
            delim, is_raw = str_state
            if is_raw:
                j = text.find(delim, i)
                if j < 0:
                    return str_state, 0
                i = j + len(delim)
                str_state = None
            else:
                ch = text[i]
                if ch == "\\":
                    i += 2
                elif ch == '"':
                    i += 1
                    str_state = None
                else:
                    i += 1
            continue
        if depth > 0:
            depth, rest = _walk(text[i:], "/*", "*/", depth, True)
            if depth > 0:
                return None, depth
            i = n - len(rest)
            continue
        ch = text[i]
        if ch == "/" and text[i:i + 2] == "//":
            break
        if ch == "/" and text[i:i + 2] == "/*":
            depth = 1
            i += 2
            continue
        if ch == '"':
            str_state = ('"', False)
            i += 1
            continue
        if ch in ("r", "b", "c") and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            m = _RS_RAW_STR.match(text, i)
            if m:
                str_state = ('"' + m.group(1), True)
                i = m.end()
                continue
        if ch == "'" or (ch == "b" and text[i:i + 2] == "b'" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"))):
            m = _RS_CHAR.match(text, i)
            if m:
                i = m.end()
                continue
        i += 1
    return str_state, depth


def _scan_java_tail(text, in_text_block):
    """Advance Java text-block (\"\"\"...\"\"\") and block-comment state across a code fragment.
    Returns (in_text_block, block_depth) left open at end of text."""
    i, n = 0, len(text)
    depth = 0
    while i < n:
        if in_text_block:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                i += 2
            elif text[i:i + 3] == '"""':
                in_text_block = False
                i += 3
            else:
                i += 1
            continue
        if depth > 0:
            j = text.find("*/", i)
            if j < 0:
                return False, 1
            depth = 0
            i = j + 2
            continue
        ch = text[i]
        if ch == "/" and text[i:i + 2] == "//":
            break
        if ch == "/" and text[i:i + 2] == "/*":
            depth = 1
            i += 2
            continue
        if ch == '"' and text[i:i + 3] == '"""':
            in_text_block = True
            i += 3
            continue
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n and text[i] != q:
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        i += 1
    return in_text_block, depth


_SWIFT_RAW_ML = re.compile(r'(#+)"""')
_SWIFT_RAW_SL = re.compile(r'(#+)"')


def _scan_swift_tail(text, str_state):
    """Advance Swift multiline/raw string and nested block-comment state across a code fragment.
    str_state is None or (close_delim, hashes_str) for an open multiline string.
    Returns (str_state, block_depth) left open at end of text."""
    i, n = 0, len(text)
    depth = 0
    while i < n:
        if str_state is not None:
            close_delim, hashes = str_state
            esc_prefix = "\\" + hashes
            if text.startswith(esc_prefix, i) and i + len(esc_prefix) < n:
                i += len(esc_prefix) + 1
            elif text.startswith(close_delim, i):
                i += len(close_delim)
                str_state = None
            else:
                i += 1
            continue
        if depth > 0:
            depth, rest = _walk(text[i:], "/*", "*/", depth, True)
            if depth > 0:
                return None, depth
            i = n - len(rest)
            continue
        ch = text[i]
        if ch == "/" and text[i:i + 2] == "//":
            break
        if ch == "/" and text[i:i + 2] == "/*":
            depth = 1
            i += 2
            continue
        if ch == "#":
            m_ml = _SWIFT_RAW_ML.match(text, i)
            if m_ml:
                hashes = m_ml.group(1)
                str_state = ('"""' + hashes, hashes)
                i = m_ml.end()
                continue
            m_sl = _SWIFT_RAW_SL.match(text, i)
            if m_sl:
                hashes = m_sl.group(1)
                close_sl = '"' + hashes
                esc_prefix = "\\" + hashes
                i = m_sl.end()
                while i < n:
                    if text.startswith(esc_prefix, i) and i + len(esc_prefix) < n:
                        i += len(esc_prefix) + 1
                    elif text.startswith(close_sl, i):
                        i += len(close_sl)
                        break
                    else:
                        i += 1
                continue
        if ch == '"':
            if text[i:i + 3] == '"""':
                str_state = ('"""', "")
                i += 3
                continue
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            if i < n:
                i += 1
            continue
        i += 1
    return str_state, depth


def scan(lines, path, language=None):
    """Per line: 'blank', 'comment' (only a comment, block comments included) or 'code'."""
    if lines and (language or lines[0].startswith("#!")) and path not in _SEEN:
        register(path, language, lines[0])
    sp = spec(path)
    blocks = sorted(_blocks(sp), key=lambda x: -len(x[0]))  # --[[ before --, /** before /*
    nest = sp.get("nest")
    is_java = (language == "java") or path.endswith(".java")
    is_swift = (language == "swift") or path.endswith(".swift")
    track_str = bool(nest and "//" in sp.get("line", []) and ["/*", "*/"] in sp.get("block", []))
    out, close, depth, opener, str_state = [], None, 0, None, None
    java_tb = False
    swift_str = None
    for ln in lines:
        s = ln.strip()
        if java_tb:
            out.append("code")
            java_tb, bd = _scan_java_tail(ln, True)
            if bd > 0:
                close, depth, opener = "*/", bd, "/*"
            continue
        if swift_str is not None:
            out.append("code")
            swift_str, bd = _scan_swift_tail(ln, swift_str)
            if bd > 0:
                close, depth, opener = "*/", bd, "/*"
            continue
        if str_state is not None:
            out.append("code")
            str_state, bd = _scan_code_tail(ln, str_state)
            if bd > 0:
                close, depth, opener = "*/", bd, "/*"
            continue
        if close is not None:
            out.append("comment")
            depth, rest = _walk(s, opener, close, depth, nest)
            if depth == 0:
                close = None
                rest = rest.strip()
                if rest and not _line_start(rest, rest, sp):
                    out[-1] = "code"
                    if is_java:
                        java_tb, bd = _scan_java_tail(rest, False)
                        if bd > 0:
                            close, depth, opener = "*/", bd, "/*"
                    elif is_swift:
                        swift_str, bd = _scan_swift_tail(rest, None)
                        if bd > 0:
                            close, depth, opener = "*/", bd, "/*"
                    elif track_str:
                        str_state, bd = _scan_code_tail(rest, None)
                        if bd > 0:
                            close, depth, opener = "*/", bd, "/*"
            continue
        if not s:
            out.append("blank")
            continue
        kind = None
        for a, b, own in blocks:
            if s.startswith(a) and (not own or s == a or s.startswith(a + " ")):
                body = s[len(a):]
                if own:
                    kind, close, depth, opener = "comment", b, 1, a
                    break
                d, rest = _walk(body, a, b, 1, nest)
                if d == 0:
                    rest = rest.strip()
                    kind = "comment" if not rest or _line_start(rest, rest, sp) else "code"
                    if kind == "code" and is_java:
                        java_tb, bd = _scan_java_tail(rest, False)
                        if bd > 0:
                            close, depth, opener = "*/", bd, "/*"
                    elif kind == "code" and is_swift:
                        swift_str, bd = _scan_swift_tail(rest, None)
                        if bd > 0:
                            close, depth, opener = "*/", bd, "/*"
                    elif kind == "code" and track_str:
                        str_state, bd = _scan_code_tail(rest, None)
                        if bd > 0:
                            close, depth, opener = "*/", bd, "/*"
                else:
                    kind, close, depth, opener = "comment", b, d, a
                break
        if kind is None:
            kind = "comment" if _line_start(s, ln, sp) else "code"
            if kind == "code" and is_java:
                java_tb, bd = _scan_java_tail(ln, False)
                if bd > 0:
                    close, depth, opener = "*/", bd, "/*"
            elif kind == "code" and is_swift:
                swift_str, bd = _scan_swift_tail(ln, None)
                if bd > 0:
                    close, depth, opener = "*/", bd, "/*"
            elif kind == "code" and track_str:
                str_state, bd = _scan_code_tail(ln, None)
                if bd > 0:
                    close, depth, opener = "*/", bd, "/*"
        out.append(kind)
    return out


def comment_only(line, path):
    """True for a line that holds only a comment (a line comment, or a block opened and closed on it)."""
    return bool(line.strip()) and scan([line], path)[0] == "comment"


def comment_text(line, path):
    """The text of the comment on a line (after the first comment marker on it), or None."""
    sp = spec(path)
    s = line.strip()
    m = _line_start(s, line, sp)
    if m:
        return s[len(m):] if s.startswith(m) else line[len(m):]
    best = None
    for mk in sp.get("line", []) + [a for a, _ in sp.get("block", [])]:
        i = line.find(mk)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, mk)
    return line[best[0] + len(best[1]):] if best else None


def _strip(text, sp):
    """The words of a comment line without its markers."""
    t = text.strip()
    for a, b, _ in sorted(_blocks(sp) + [(a, b, False) for a, b in sp.get("doc_block", [])], key=lambda x: -len(x[0])):
        if t.startswith(a):
            t = t[len(a):]
        if t.endswith(b):
            t = t[:-len(b)]
    for m in sorted(sp.get("doc_line", []) + sp.get("line", []) + sp.get("line_start", []) + sp.get("line_col1", []),
                    key=len, reverse=True):
        if t.startswith(m):
            t = t[len(m):]
            if m.strip():
                t = t.lstrip(m.strip()[-1])  # //// and %% count as their marker
            break
    t = t.strip()
    if t.startswith("*") and not t.startswith("*/"):
        t = t[1:]  # the leading star of a block's inner line
    return t.strip()


def is_directive(text, path):
    """True when a comment's text is an instruction to a tool (NOLINT, # type: ignore, SPDX lines, ...)."""
    t = (text or "").strip()
    return any(t.startswith(d) for d in spec(path).get("directives", []) + DIRECTIVES)


def blocks(lines, path):
    """Comment blocks: [(first line, last line, text)], 1-based; a blank line ends a block, and directive lines
    are left out. Docstrings that stand alone are blocks too."""
    sp = spec(path)
    kinds = scan(lines, path)
    out, i = [], 0
    quotes = sp.get("docstring", [])
    while i < len(lines):
        s = lines[i].strip()
        q = next((x for x in quotes if s.startswith(x) or s[1:].startswith(x) and s[:1] in "rRuUbB"), None)
        if q:
            j, body = i, s[s.index(q) + 3:]
            if q in body:
                text = body.split(q)[0]
            else:
                buf = [body]
                j += 1
                while j < len(lines) and q not in lines[j]:
                    buf.append(lines[j].strip())
                    j += 1
                if j < len(lines):
                    buf.append(lines[j].split(q)[0].strip())
                text = " ".join(buf)
            out.append((i + 1, j + 1, " ".join(text.split())))
            i = j + 1
            continue
        if kinds[i] == "comment":
            j = i
            while j + 1 < len(lines) and kinds[j + 1] == "comment":
                j += 1
            words = [x for x in (_strip(lines[k], sp) for k in range(i, j + 1)) if x and not is_directive(x, path)]
            out.append((i + 1, j + 1, " ".join(words)))
            i = j + 1
            continue
        i += 1
    return out


def paragraphs(lines, a, b, path):
    """The paragraphs of the comment block a..b (1-based), split at empty comment lines: [(first, last, text)].
    A licence notice is one paragraph; the description after it is another."""
    sp = spec(path)
    out, cur = [], []
    for k in range(a, b + 1):
        t = _strip(lines[k - 1], sp)
        if t and not is_directive(t, path):
            cur.append((k, t))
        elif cur and not t:
            out.append((cur[0][0], cur[-1][0], " ".join(x for _, x in cur)))
            cur = []
    if cur:
        out.append((cur[0][0], cur[-1][0], " ".join(x for _, x in cur)))
    return out


def clean(text, path):
    """A comment's words without its markers, lines joined; None when empty or only directives and licence
    paragraphs (a block is split at empty comment lines, and only the licence paragraph is the notice)."""
    sp = spec(path) or TYPES.get("c-family", {})
    keep, cur = [], []
    for ln in (text or "").split("\n") + [""]:
        t = _strip(ln, sp)
        if t and not is_directive(t, path):
            cur.append(t)
        elif not t and cur:
            if not is_licence(" ".join(cur)):
                keep.append(" ".join(cur))
            cur = []
    return " ".join(keep) or None


def is_licence(text):
    return bool(LICENCE.search(text or ""))


def _first_sentence(text):
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    return (m.group(1) if m else text)[:300] or None


def leading_comment(text, path):
    """The first sentence of the first comment at the top of a file that is not a copyright or licence notice
    or a tool directive (see leading_evidence); None without one."""
    return leading_evidence(text, path)["text"]


def comment_above(lines, line, path):
    """The text of the comment block that ends on the line just above a declaration at line (1-based), or None;
    a licence notice or a directive does not count."""
    for a, b, t in blocks(lines, path):
        if b == line - 1 and t:
            paras = [p for p in paragraphs(lines, a, b, path) if not is_licence(p[2])] if is_licence(t) else [(a, b, t)]
            return paras[-1][2] if paras else None
        if a >= line:
            break
    return None


def doc_form(lines, line, path):
    """True when the declaration at line (1-based) has a comment in one of its type's documentation forms
    (///, /** */, ...): in the comment block just above it, or trailing on its own line (///<)."""
    sp = spec(path)
    marks = sp.get("doc_line", []) + [a for a, _ in sp.get("doc_block", [])]
    if not marks or not 1 <= line <= len(lines):
        return False
    if any(m + "<" in lines[line - 1] for m in marks):
        return True
    for a, b, _ in blocks(lines, path):
        if b == line - 1:
            return any(lines[k - 1].strip().startswith(m) for k in range(a, b + 1) for m in marks)
        if a >= line:
            break
    return False


def declaration_start(lines, line, path, most=4):
    """The first line (1-based) of a declaration whose name is spelled at line: walks up over code lines that
    continue it (a template<...> line, a return type on its own line), stopping at a blank or comment line,
    a preprocessor line, or a line that ends a statement or block (; { } or an access label)."""
    first = line
    while first > 1 and line - first < most:
        prev = lines[first - 2]
        t = prev.strip()
        if not t or (t.startswith("#") and not t.startswith("#[")) or t.endswith((";", "{", "}", ":", ",")) or scan([prev], path)[0] != "code":
            break
        first -= 1
    return first


def evidence(lines, line, path, comment_blocks=None):
    """The comment a declaration at line (1-based) carries, as evidence the reader can check:
    {"kind": "doc-form" | "plain" | "none", "lines": [first, last] or None, "text": its first line or None}.
    The block just above counts (a licence notice or a directive does not), or a comment on the line itself.
    When comment_blocks is given, reuse it (either blocks(lines, path) or {end_line: (first, last, text)})."""
    sp = spec(path)
    if not sp or not 1 <= line <= len(lines):
        return {"kind": "none", "lines": None, "text": None}
    marks = sp.get("doc_line", []) + [a for a, _ in sp.get("doc_block", [])] + sp.get("docstring", [])
    if isinstance(comment_blocks, dict):
        blk = comment_blocks.get(line - 1)
    else:
        blk = None
        for a, b, t in blocks(lines, path) if comment_blocks is None else comment_blocks:
            if b == line - 1:
                blk = (a, b, t)
                break
            if a >= line:
                break
    if blk is not None:
        a, b, t = blk
        if t and is_licence(t):
            paras = [p for p in paragraphs(lines, a, b, path) if not is_licence(p[2])]
            if paras and paras[-1][1] == b:
                a, t = paras[-1][0], paras[-1][2]
            else:
                t = ""
        if t:
            doc = any(lines[k - 1].strip().startswith(m) for k in range(a, b + 1) for m in marks)
            return {"kind": "doc-form" if doc else "plain", "lines": [a, b], "text": t.split(". ")[0][:160]}
    own = comment_text(lines[line - 1], path)
    if own and own.strip() and scan([lines[line - 1]], path)[0] == "code":
        doc = any(m + "<" in lines[line - 1] for m in marks)
        return {"kind": "doc-form" if doc else "plain", "lines": [line, line],
                "text": _strip(own, sp).lstrip("<").strip()[:160] or None}
    return {"kind": "none", "lines": None, "text": None}


def leading_evidence(text, path):
    """The leading comment with its evidence: {"text": first sentence or None, "lines": [a, b] or None,
    "skipped": [{"lines": [a, b], "why": "licence" | "directive" | "empty"}]} for the comments passed over."""
    lines = (text or "").split("\n")
    kinds = scan(lines, path)
    sp = spec(path)
    bl = {a: (b, t) for a, b, t in blocks(lines, path)}
    out = {"text": None, "lines": None, "skipped": []}
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s or s.startswith("#!") and i == 0:
            i += 1
            continue
        if (i + 1) in bl:
            b, t = bl[i + 1]
            for pa, pb, pt in paragraphs(lines, i + 1, b, path) if not sp.get("docstring") or kinds[i] == "comment" \
                    else [(i + 1, b, t)]:
                if pt and not is_licence(pt):
                    out.update(text=_first_sentence(pt), lines=[pa, pb])
                    return out
                out["skipped"].append({"lines": [pa, pb], "why": "licence"})
            if not t:
                out["skipped"].append({"lines": [i + 1, b], "why": "directive or empty"})
            i = b
            continue
        if kinds[i] == "code" and sp.get("preprocessor") and re.match(r"#\s*(ifndef|define|pragma\s+once)\b", s):
            i += 1
            continue
        return out
    return out


def include_guard(text, path):
    """The macro of a header's include guard (#ifndef X then #define X as the first code lines), or None."""
    if not spec(path).get("preprocessor"):
        return None
    lines = (text or "").split("\n")
    code = [lines[i].strip() for i, k in enumerate(scan(lines, path)) if k == "code"][:2]
    if len(code) == 2:
        a = re.match(r"#\s*ifndef\s+(\w+)", code[0])
        b = re.match(r"#\s*define\s+(\w+)\s*$", code[1])
        if a and b and a.group(1) == b.group(1):
            return a.group(1)
    return None


def labelled(text, path, language=None):
    """[(line, label, text)] of the comments that start with a label of the vocabulary (TODO, FIXME, NOTE, ...),
    followed by the end, a colon, a bracket or a space."""
    if not LABELS:
        return []
    lines = (text or "").split("\n")
    kinds = scan(lines, path, language)
    sp = spec(path)
    if not sp:
        return []
    alt = "|".join(re.escape(x) for x in sorted(LABELS, key=len, reverse=True))
    pat = re.compile(r"^(?:[@\\](?=todo\b))?(" + alt + r")(?=$|[\s:(\[])")
    out = []
    for no, ln in enumerate(lines, 1):
        t = ln if kinds[no - 1] == "comment" else comment_text(ln, path) if kinds[no - 1] == "code" else None
        if t is None:
            continue
        t = _strip(t, sp) if kinds[no - 1] == "comment" else t.strip().lstrip("/*#;%!-").strip()
        m = pat.match(t)
        if m:
            body = re.sub(r"^[\s:]+|\s*(\*/|-->|#\}|-\})\s*$", "", t[m.end():])
            out.append((no, m.group(1), body[:200]))
    return out


configure()
