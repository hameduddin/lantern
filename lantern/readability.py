r"""Data for readability: the math symbol of each code identifier, a glossary with its matches in the
notes, and the boilerplate spans of each source file. Written into the knowledge database by
'lantern build-db'; the page reads only the database.

1. symbol_math: the \codemap{...} tables of the math notes (columns Symbol, Code, Type) read per file
   section (\filesec{path}{label}); one row per code identifier.
2. glossary: docs/lantern/glossary.json, and glossary_matches: where each term occurs in the text
   fields of the knowledge items.
3. boilerplate: line spans of include blocks, error-check wrappers, logging and blank or comment-only
   runs, from the file text and the statements table.
"""

import json
import os
import re
from collections import defaultdict


GLOSSARY_FILE = "glossary.json"
FOLDERS_FILE = "folders.json"
GLOSSARY_FORMAT = 1
CASES = ("exact", "fold")
FOUND_BAD = ("none", "nofile")

# ------------------------------------------------------------------------------------------------
# 1. codemap tables


def _strip_comments(text):
    return "\n".join(re.sub(r"(?<!\\)%.*$", "", ln) for ln in text.split("\n"))


def _group(s, i):
    """The brace group that opens at s[i]: (content, index after it); (None, len(s)) if it never closes."""
    depth = 0
    j = i
    while j < len(s):
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return s[i + 1:j], j + 1
        j += 1
    return None, len(s)


def _split_top(s, sep):
    r"""Split at brace depth 0 on a row end (sep "row": a double backslash) or a cell separator (sep "cell": &)."""
    out, depth, cur, j = [], 0, [], 0
    while j < len(s):
        c = s[j]
        if c == "\\":
            if sep == "row" and s[j + 1:j + 2] == "\\" and depth == 0:
                out.append("".join(cur))
                cur = []
                j += 2
                continue
            cur.append(s[j:j + 2])
            j += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        if c == "&" and sep == "cell" and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        j += 1
    out.append("".join(cur))
    return out


def unescape_tex(s):
    s = s.replace("\\textunderscore", "_").replace("\\textasciitilde", "~").replace("\\allowbreak", "")
    return re.sub(r"\\([_{}#%&$])", r"\1", s)


IDENT = r"[A-Za-z_]\w*"
HEAD = re.compile(rf"(?:::)?({IDENT}(?:(?:::|\.|->){IDENT})*)")


def split_commas(s):
    """Split a math fragment at commas outside braces and parentheses."""
    out, depth, cur = [], 0, []
    for c in s:
        if c in "{(":
            depth += 1
        elif c in "})":
            depth -= 1
        if c == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
    out.append("".join(cur).strip())
    return [x for x in out if x]


def _code_open():
    return "\\" + MATH["code_macro"] + "{"


def code_items(cell):
    r"""The code items of a Code cell, in order: [{"code", "role", "identifier"}]. role: primary; related
    (inside parentheses, such as a type or an option field); part (after '=' or a product, such as the
    operands of h = fd_rel * re). identifier is None when the item names no identifier (\dots, "u")."""
    items, pos, depth, after_eq = [], 0, 0, False
    while True:
        k = cell.find(_code_open(), pos)
        text = cell[pos:k if k >= 0 else len(cell)]
        for c in text:
            depth += (c == "(") - (c == ")")
        depth = max(depth, 0)
        if "," in text or ";" in text:
            after_eq = False
        elif "=" in text or "\\cdot" in text:
            after_eq = True
        if k < 0:
            break
        body, pos = _group(cell, k + len(_code_open()) - 1)
        if body is None:
            break
        code = unescape_tex(body).strip()
        m = None if code.startswith("_") else HEAD.match(code)
        items.append({"code": code, "identifier": m.group(1) if m else None,
                      "role": "related" if depth > 0 else ("part" if after_eq else "primary")})
    return items


def plain_cell(cell):
    r"""A Type cell as plain text: \code{x} becomes x; math stays between dollar signs."""
    out, pos = [], 0
    while True:
        k = cell.find(_code_open(), pos)
        if k < 0:
            out.append(cell[pos:])
            break
        out.append(cell[pos:k])
        body, pos = _group(cell, k + len(_code_open()) - 1)
        out.append(unescape_tex(body or ""))
    return re.sub(r"\s+", " ", unescape_tex("".join(out))).strip()


def occurs(identifier, text):
    """'exact' when the identifier as written is in the text (as whole words), 'member' when only its
    last component is (NeutralOptions::ds as ds), else 'none'."""
    def word(s):
        return re.search(r"(?<!\w)" + re.escape(s) + r"(?!\w)", text)
    if word(identifier):
        return "exact"
    last = re.split(r"::|\.|->", identifier)[-1]
    return "member" if word(last) else "none"


def _found(identifier, text, path, paths, text_of):
    """occurs() in the file, else 'companion' when the file next to it (foo.cpp, foo.hpp) has it."""
    f = occurs(identifier, text)
    if f != "none":
        return f
    stem = os.path.splitext(os.path.basename(path))[0]
    for p in sorted(paths):
        if p != path and os.path.splitext(os.path.basename(p))[0] == stem and text_of(p):
            if occurs(identifier, text_of(p)) != "none":
                return "companion"
    return "none"


def resolve_path(sec, paths):
    r"""The indexed file a file-section path names: exact, else the path that ends with it; ties go to the
    first of [math] prefer_paths that matches, then the shortest path."""
    if sec in paths:
        return sec, None
    cands = sorted(p for p in paths if p.endswith("/" + sec))
    if not cands:
        return sec, "not an indexed file"
    pref = list(MATH.get("prefer_paths") or [])
    cands.sort(key=lambda p: (next((i for i, q in enumerate(pref) if p.startswith(q)), len(pref)), len(p), p))
    return cands[0], (f"ambiguous, took {cands[0]} of {len(cands)}" if len(cands) > 1 else None)


def parse_codemaps(math_dir, paths, text_of):
    r"""Rows of the codemap tables and the problems met. paths: the indexed file paths; text_of(path) the
    text of a file (None when unknown). Row keys: tex_file, seq, sec_path, path, label, identifier, short,
    code, role, math, symbol_cell, paired, meaning, found."""
    rows, problems = [], []
    seq = 0
    for name in sorted(os.listdir(math_dir)):
        if not name.endswith(".tex") or name in MATH["skip_files"]:
            continue
        with open(os.path.join(math_dir, name), encoding="utf-8") as f:
            s = _strip_comments(f.read())
        fm, mm = re.escape(MATH["file_macro"]), re.escape(MATH["map_macro"])
        events = sorted([(m.start(), "sec", m) for m in re.finditer(r"\\" + fm + r"\{", s)] +
                        [(m.start(), "map", m) for m in re.finditer(r"\\" + mm + r"\{", s)], key=lambda e: e[0])
        sec = label = None
        for at, kind, m in events:
            if kind == "sec":
                a, j = _group(s, m.end() - 1)
                b, _ = _group(s, j)
                sec, label = unescape_tex(a or "").strip(), (b or "").strip()
                continue
            body, _ = _group(s, m.end() - 1)
            if body is None:
                problems.append((name, sec, label, "codemap", "braces do not close"))
                continue
            path, why = resolve_path(sec, paths) if sec else (None, "code map before any file section")
            if why:
                problems.append((name, sec, label, "file", why))
            text = text_of(path) if path else None
            for raw in _split_top(body, "row"):
                raw = raw.strip()
                if not raw:
                    continue
                cells = _split_top(raw, "cell")
                if len(cells) != 3:
                    problems.append((name, sec, label, "row", f"{len(cells)} cells: {raw[:60]}"))
                    continue
                symc, codec, typec = (c.strip() for c in cells)
                segs = re.findall(r"\$([^$]*)\$", symc)
                items = code_items(codec)
                for it in items:
                    if it["identifier"] is None and it["code"] not in ("\\dots", "\\ldots"):
                        problems.append((name, sec, label, "skipped", f"{it['code']} names no identifier"))
                prim = [it for it in items if it["identifier"] and it["role"] == "primary"]
                parts = segs
                if len(prim) > 1 and len(segs) != len(prim):
                    flat = [x for sg in segs for x in split_commas(sg)]
                    parts = flat if len(flat) == len(prim) else segs
                paired = len(prim) > 1 and len(parts) == len(prim)
                whole = ", ".join(segs) if segs else "\\text{" + symc + "}"
                cur, k = whole, -1
                for it in items:
                    if not it["identifier"]:
                        continue
                    if it["role"] == "primary":
                        k += 1
                        cur = parts[k] if paired else whole
                    ident = it["identifier"]
                    seq += 1
                    rows.append({
                        "tex_file": name, "seq": seq, "sec_path": sec, "path": path, "label": label,
                        "identifier": ident, "short": re.split(r"::|\.|->", ident)[-1], "code": it["code"],
                        "role": it["role"], "math": cur, "symbol_cell": symc, "paired": int(paired),
                        "meaning": plain_cell(typec),
                        "found": "nofile" if text is None else _found(ident, text, path, paths, text_of)})
    return rows, problems


# ------------------------------------------------------------------------------------------------
# 2. glossary


def load_glossary(knowledge_dir):
    """The glossary dict, or None when the knowledge directory has none."""
    p = os.path.join(knowledge_dir, GLOSSARY_FILE)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def term_aliases(t):
    """[(text, case)] a term matches: its own name first, then its aliases (a string takes the term's case)."""
    case = t.get("case", "fold")
    out = [(t["term"], case)]
    for a in t.get("aliases") or []:
        out.append((a, case) if isinstance(a, str) else (a["text"], a.get("case", case)))
    return out


def alias_regex(text, case, plural=True):
    """Whole words, not part of an identifier or a file name (floquet.cpp, src/floquet); a space or hyphen
    inside the alias matches a run of spaces and hyphens; an optional plural s or es after an alias that
    ends in a letter."""
    parts = re.split(r"(?<=[\w+])[\s\-]+(?=\w)", text.strip())
    body = r"[\s\-]+".join(re.escape(p) for p in parts)
    if plural and text[-1:].isalpha() and len(text) > 2:
        body += r"(?:e?s)?"
    # not part of an identifier or a file name: no word character or slash before or after, no
    # 'name.' before it or '.name' after it, no '::' on either side
    return re.compile(r"(?<![A-Za-z0-9_/])(?<![A-Za-z0-9_]\.)(?<!::)" + body + r"(?![A-Za-z0-9_/])(?!\.[A-Za-z0-9_])(?!::)",
                      re.I if case == "fold" else 0)


def compile_glossary(g):
    """[(term id, regex)] for every alias of every term."""
    out = []
    for t in (g or {}).get("terms") or []:
        for text, case in term_aliases(t):
            out.append((t["id"], alias_regex(text, case, t.get("plural", True))))
    return out


MASK = re.compile(r"\[\[.*?\]\]|`[^`]*`|\$[^$]*\$", re.S)


def find_matches(text, compiled):
    """Non-overlapping matches [(start, end, term id)] in text, longest first, never inside a code span
    (backticks), a [[link]] or a math span; ties go to the earlier start, then to the earlier term."""
    blocked = [(m.start(), m.end()) for m in MASK.finditer(text)]
    cands = []
    for tid, rx in compiled:
        for m in rx.finditer(text):
            if not any(a < m.end() and m.start() < b for a, b in blocked):
                cands.append((m.start(), m.end(), tid))
    cands.sort(key=lambda c: (-(c[1] - c[0]), c[0]))
    taken, out = [], []
    for a, b, tid in cands:
        if any(a < y and x < b for x, y in taken):
            continue
        taken.append((a, b))
        out.append((a, b, tid))
    return sorted(out)


def utf16(s, i):
    """Offset i of s in UTF-16 code units, which is what the page's JavaScript counts."""
    return len(s[:i].encode("utf-16-le")) // 2


TEXT_FIELDS = ("title", "plain", "analogy", "label", "explanation", "explain", "note", "summary", "description")


def item_text_fields(item):
    return [(k, item[k]) for k in TEXT_FIELDS if isinstance(item.get(k), str) and item[k]]


def match_item(target, item, compiled):
    """Rows (target, field, term id, offset, length, text) for one knowledge item: the first occurrence of
    each term over the item's text fields in TEXT_FIELDS order; a longer match wins an overlap."""
    seen, rows = set(), []
    for field, text in item_text_fields(item):
        for a, b, tid in find_matches(text, compiled):
            if tid in seen:
                continue
            seen.add(tid)
            rows.append((target, field, tid, utf16(text, a), utf16(text, b) - utf16(text, a), text[a:b]))
    return rows


def check_glossary(g, labels=None, names=None):
    """Errors in a glossary dict. labels: math labels it may link (None: not checked); names: indexed
    qualified symbol names (None: not checked)."""
    errs = []
    if not isinstance(g, dict) or g.get("format") != GLOSSARY_FORMAT or not isinstance(g.get("terms"), list):
        return [f"glossary: expected {{format: {GLOSSARY_FORMAT}, terms: [...]}}"]
    ids, seen = set(), {}
    for i, t in enumerate(g["terms"]):
        w = f"glossary term #{i} {t.get('id') if isinstance(t, dict) else t!r}"
        if not isinstance(t, dict):
            errs.append(w + ": not an object")
            continue
        tid = t.get("id")
        if not isinstance(tid, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.\-]*", tid or ""):
            errs.append(w + ": id must be a lowercase slug")
        elif tid in ids:
            errs.append(w + ": duplicate id")
        ids.add(tid)
        if not t.get("term") or not isinstance(t.get("term"), str):
            errs.append(w + ": no term")
            continue
        if t.get("case", "fold") not in CASES:
            errs.append(w + ": case must be exact or fold")
        al = t.get("aliases", [])
        if not isinstance(al, list):
            errs.append(w + ": aliases must be a list")
            al = []
        for a in al:
            if not (isinstance(a, str) and a) and not (isinstance(a, dict) and a.get("text") and a.get("case", "fold") in CASES):
                errs.append(w + f": bad alias {a!r}")
        for text, _ in term_aliases(t):
            if not isinstance(text, str):
                continue
            key = re.sub(r"[\s\-]+", " ", text).lower()
            other = seen.get(key)
            if other and other != tid:
                errs.append(w + f": alias {text!r} is also an alias of {other}")
            seen[key] = tid
        p = t.get("plain")
        if not isinstance(p, str) or not p.strip():
            errs.append(w + ": no plain definition")
        elif re.search(r"[.!?][\"')]*\s+[A-Z]", p):
            errs.append(w + ": the definition must be one sentence")
        if t.get("label") and labels is not None and t["label"] not in labels:
            errs.append(w + f": unknown math label {t['label']}")
        if t.get("symbol") and names is not None and t["symbol"] not in names:
            errs.append(w + f": symbol {t['symbol']} matches no indexed symbol")
        pv = t.get("provenance")
        if not isinstance(pv, dict) or not (pv.get("generated_by") or {}).get("model") or "reviewed" not in pv:
            errs.append(w + ": no provenance (generated_by.model and reviewed)")
    s = json.dumps(g, ensure_ascii=False)
    if chr(0x2014) in s or chr(0x2013) in s:
        errs.append("glossary: em or en dash present")
    return errs


# ------------------------------------------------------------------------------------------------
# 3. boilerplate

MIN_RUN = 2  # shortest run of blank or comment-only lines that is recorded
INCLUDE_CPP = re.compile(r"^\s*#\s*include\b")
INCLUDE_PY = re.compile(r"^(?:import\s|from\s+\S+\s+import\b)")
INCLUDE_RS = re.compile(r"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?(?:use\b|extern[ \t]+crate\b|mod[ \t]+\w+[ \t]*;)")
INCLUDE_GO = re.compile(r"^[ \t]*import\b")
INCLUDE_JAVA = re.compile(r"^[ \t]*import\b")
INCLUDE_SWIFT = re.compile(r"^[ \t]*(?:@\w+(?:\([^)]*\))?[ \t]+)*(?:(?:public|internal|private|fileprivate|package)[ \t]+)?import\b")
INCLUDE_TS = re.compile(r"^[ \t]*import\b")
_NEVER_MATCH = re.compile(r"a^")
INCLUDE_BY_LANG = {
    "py": INCLUDE_PY, "rs": INCLUDE_RS, "go": INCLUDE_GO, "java": INCLUDE_JAVA,
    "swift": INCLUDE_SWIFT, "ts": INCLUDE_TS, "config": _NEVER_MATCH, "cpp": INCLUDE_CPP,
}
# Error-check and logging calls: generic forms plus those of well-known libraries (defaults); a project adds
# its own under [conventions] check_calls and log_calls in lantern.toml (see configure).
CHECK_NAMES = [r"check", r"CHECK_\w+", r"[A-Z][A-Z0-9]*_CHECK\w*", r"PetscCall\w*", r"PetscCheck\w*",
               r"PetscAssert\w*", r"CHKERR\w*", r"SETERR\w*"]


def _check_call(names):
    return re.compile(r"^(?:[\w:<>]+\s+)?(?:ierr\s*=\s*)?(?:[A-Za-z_]\w*::)*(?:" + "|".join(names) + r")\s*\(")


CHECK_CALL = _check_call(CHECK_NAMES)
CHECK_ASSIGN = re.compile(r"^(?:PetscErrorCode\s+)?ierr\s*=")
CHECK_IF = re.compile(
    r"^if\s*\(\s*!?\s*(?:ierr|info|err|errc|rc|ret|retval|status|stat|error|herr)\s*"
    r"(?:\)|(?:!=|==|<|>|<=|>=)\s*(?:0|\w*SUCCESS\w*)\s*\))")
CHECK_IF_MAX_LINES = 6
CHECK_RS_DEFAULT = re.compile(
    r"^(?:(?:std|core)::)?(?:assert|assert_eq|assert_ne|debug_assert|debug_assert_eq|debug_assert_ne|"
    r"assert_matches)!\s*[(\[{]")
CHECK_RS = CHECK_RS_DEFAULT
LOG_CPP = re.compile(
    r"^(?:std::)?(?:fprintf\s*\(\s*(?:stderr|stdout)\b|printf\s*\(|puts\s*\(|fputs\s*\(.*\b(?:stderr|stdout)\b|"
    r"fflush\s*\(\s*(?:stderr|stdout)\s*\)|(?:cerr|cout|clog)\s*<<)|"
    r"^(?:PetscCall\w*\s*\(\s*)?Petsc(?:F|Synchronized)*Printf\w*\s*\(|^Kokkos::printf\s*\(|^warn\w*\s*\(")
LOG_CPP_DEFAULT = LOG_CPP
LOG_PY = re.compile(
    r"^(?:print\s*\(.*\bfile\s*=\s*sys\.std(?:err|out)|sys\.std(?:err|out)\.(?:write|flush)\s*\(|"
    r"logging\.\w+\s*\(|log(?:ger)?\.(?:debug|info|warning|error|critical)\s*\()")
LOG_RS_DEFAULT = re.compile(
    r"^(?:(?:tracing|log)::(?:trace|debug|info|warn|error)|"
    r"(?:std::)?(?:eprintln|println|dbg)|trace|debug|info|warn|error)!\s*[(\[{]")
LOG_RS = LOG_RS_DEFAULT
LOG_GO = re.compile(r"^(?:fmt\.(?:Print|Printf|Println|Fprint|Fprintf|Fprintln)|log\.(?:Print|Printf|Println|Fatal|Fatalf)|slog\.(?:Debug|Info|Warn|Error))\s*\(")
LOG_JAVA = re.compile(r"^(?:System\.(?:out|err)\.(?:print|println|printf)|(?:log|logger|LOG|LOGGER)\.(?:trace|debug|info|warn|error|fine|finer|finest|warning|severe))\s*\(")
LOG_JAVA_DEFAULT = LOG_JAVA
LOG_SWIFT_DEFAULT = re.compile(r"^(?:print|debugPrint|NSLog|os_log)\s*\(|^(?:log|logger)\.(?:trace|debug|info|notice|warning|error|critical|fault)\s*\(")
LOG_SWIFT = LOG_SWIFT_DEFAULT
LOG_TS_DEFAULT = re.compile(r"^console\.(?:log|debug|info|warn|error|trace)\s*\(|^(?:log|logger)\.(?:trace|debug|info|warn|error|fatal)\s*\(")
LOG_TS = LOG_TS_DEFAULT
CHECK_SWIFT_DEFAULT = re.compile(r"^(?:precondition|assert|assertionFailure|preconditionFailure|fatalError)\s*\(")
CHECK_SWIFT = CHECK_SWIFT_DEFAULT
LOG_BY_LANG = {
    "py": LOG_PY, "rs": LOG_RS, "go": LOG_GO, "java": LOG_JAVA,
    "swift": LOG_SWIFT, "ts": LOG_TS, "config": _NEVER_MATCH, "cpp": LOG_CPP,
}
CHECK_BY_LANG = {"rs": [CHECK_RS], "swift": [CHECK_SWIFT], "cpp": [CHECK_CALL, CHECK_ASSIGN]}

# The LaTeX conventions of the math notes (defaults; [math] in lantern.toml overrides): a file section
# \filesec{path}{label}, a code map \codemap{rows}, code inside cells \code{name}; files that only define
# macros are skipped; prefer_paths breaks ties when a section's path matches several indexed files;
# code_tag is the word of the code comment that names the equation a line implements ([<tag> label]) and pdf
# the notes PDF in the math directory; neither is set by default.
MATH = {"file_macro": "filesec", "map_macro": "codemap", "code_macro": "code", "skip_files": ["macros.tex"],
        "prefer_paths": [], "macros_file": "macros.tex", "anchors_file": "anchors.tsv", "code_tag": "", "pdf": ""}
MATH_DEFAULT = dict(MATH)


def configure(cfg):
    """Apply a project's [conventions] and [math] (lantern.config.Config) to the readers of this module."""
    global CHECK_CALL, LOG_CPP, CHECK_RS, LOG_RS, LOG_JAVA, LOG_SWIFT, CHECK_SWIFT, LOG_TS
    from lantern import comments

    comments.configure(getattr(cfg, "comments", None), getattr(cfg, "comment_labels", None))
    CHECK_CALL = _check_call(CHECK_NAMES + list(cfg.check_calls))
    LOG_CPP = re.compile(LOG_CPP_DEFAULT.pattern + "".join("|^(?:" + p + r")\s*\(" for p in cfg.log_calls))
    CHECK_RS = re.compile(
        CHECK_RS_DEFAULT.pattern + "".join(r"|^(?:" + p + r")(?:\s*!)?\s*[(\[{]" for p in cfg.check_calls))
    LOG_RS = re.compile(
        LOG_RS_DEFAULT.pattern + "".join(r"|^(?:" + p + r")(?:\s*!)?\s*[(\[{]" for p in cfg.log_calls))
    LOG_JAVA = re.compile(LOG_JAVA_DEFAULT.pattern + "".join("|^(?:" + p + r")\s*\(" for p in cfg.log_calls))
    LOG_SWIFT = re.compile(LOG_SWIFT_DEFAULT.pattern + "".join("|^(?:" + p + r")\s*\(" for p in cfg.log_calls))
    CHECK_SWIFT = re.compile(CHECK_SWIFT_DEFAULT.pattern + "".join("|^(?:" + p + r")\s*\(" for p in cfg.check_calls))
    LOG_TS = re.compile(LOG_TS_DEFAULT.pattern + "".join("|^(?:" + p + r")\s*\(" for p in cfg.log_calls))
    LOG_BY_LANG["cpp"] = LOG_CPP
    LOG_BY_LANG["rs"] = LOG_RS
    LOG_BY_LANG["java"] = LOG_JAVA
    LOG_BY_LANG["swift"] = LOG_SWIFT
    LOG_BY_LANG["ts"] = LOG_TS
    CHECK_BY_LANG["cpp"] = [CHECK_CALL, CHECK_ASSIGN]
    CHECK_BY_LANG["rs"] = [CHECK_RS]
    CHECK_BY_LANG["swift"] = [CHECK_SWIFT]
    MATH.clear()
    MATH.update(MATH_DEFAULT)
    MATH.update(cfg.math)
RANKY = r"(?:[\w.]*rank[\w.]*|root|is_root|master|is_master|leader)"
RANK0_IF = re.compile(rf"^if\s*\(\s*(?:{RANKY}\s*==\s*0|!\s*{RANKY}|is_root|master|is_master|\w*rank0\w*)\s*\)")


def _code_lines(path, lines):
    """Per line: True for a blank line, 'c' for a comment-only line (block comments included), else False."""
    from lantern.comments import scan

    return [True if k == "blank" else "c" if k == "comment" else False for k in scan(lines, path)]


def _join(lines, a, b):
    return " ".join(x.strip() for x in lines[a - 1:b])


def _merge(spans, blank):
    """Merge spans [(a, b, count)] of one kind that are separated by blank lines only."""
    out = []
    for a, b, n in sorted(spans):
        if out and all(blank[i - 1] is True for i in range(out[-1][1] + 1, a)):
            out[-1] = (out[-1][0], b, out[-1][2] + n)
        else:
            out.append((a, b, n))
    return out


def _boilerplate_lang(path, language=None):
    if language == "python" or path.endswith(".py"):
        return "py"
    if language == "rust" or path.endswith(".rs"):
        return "rs"
    if language == "go" or path.endswith(".go"):
        return "go"
    if language == "java" or path.endswith(".java"):
        return "java"
    if language == "swift" or path.endswith(".swift"):
        return "swift"
    if language in ("typescript", "javascript") or path.endswith((".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")):
        return "ts"
    if language in ("toml", "json", "yaml") or path.endswith((".toml", ".json", ".jsonc", ".yaml", ".yml")):
        return "config"
    return "cpp"


def _include_end(lines, idx, lang):
    """Last 1-based line of an import/include statement starting at 1-based idx."""
    n = len(lines)
    s = lines[idx - 1]
    if lang in ("py", "go"):
        if "(" in s and ")" not in s:
            while idx < n and ")" not in lines[idx - 1]:
                idx += 1
        return idx
    if lang == "ts":
        if "{" in s and "}" not in s:
            while idx < n and "}" not in lines[idx - 1]:
                idx += 1
        return idx
    if lang == "rs":
        depth = 0
        while idx <= n:
            code = lines[idx - 1].split("//", 1)[0]
            depth += code.count("{") - code.count("}")
            if depth <= 0 and ";" in code:
                return idx
            if idx == n:
                return idx
            idx += 1
    return idx


_RS_RAW_STR = re.compile(r'(?:[bc])?r(#*)"')
_RS_CHAR = re.compile(r"b?'(?:\\(?:u\{[0-9A-Fa-f_]+\}|x[0-9A-Fa-f]{2}|.)|[^'\\])'")


def _rs_macro_end(lines, idx):
    """Last 1-based line of a Rust macro invocation starting at 1-based idx (used when statements are absent)."""
    n = len(lines)
    depth, opened = 0, False
    str_state, block_depth = None, 0
    while idx <= n:
        line = lines[idx - 1]
        i, m = 0, len(line)
        while i < m:
            if str_state is not None:
                delim, is_raw = str_state
                if is_raw:
                    j = line.find(delim, i)
                    if j < 0:
                        break
                    i = j + len(delim)
                    str_state = None
                else:
                    ch = line[i]
                    if ch == "\\":
                        i += 2
                    elif ch == '"':
                        i += 1
                        str_state = None
                    else:
                        i += 1
                continue
            if block_depth > 0:
                if line[i:i + 2] == "/*":
                    block_depth += 1
                    i += 2
                elif line[i:i + 2] == "*/":
                    block_depth -= 1
                    i += 2
                else:
                    i += 1
                continue
            ch = line[i]
            if ch == "/" and line[i:i + 2] == "//":
                break
            if ch == "/" and line[i:i + 2] == "/*":
                block_depth = 1
                i += 2
                continue
            if ch in ("r", "b", "c") and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_")):
                rm = _RS_RAW_STR.match(line, i)
                if rm:
                    str_state = ('"' + rm.group(1), True)
                    i = rm.end()
                    continue
            if ch == "'" or (ch == "b" and line[i:i + 2] == "b'" and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_"))):
                cm = _RS_CHAR.match(line, i)
                if cm:
                    i = cm.end()
                    continue
            if ch == '"':
                str_state = ('"', False)
                i += 1
                continue
            if ch in "([{":
                depth += 1
                opened = True
            elif ch in ")]}":
                depth -= 1
                if opened and depth <= 0:
                    return idx
            i += 1
        if opened and depth <= 0:
            return idx
        if idx == n:
            return idx
        idx += 1
    return idx


def classify_boilerplate(path, text, stmts, language=None):
    """Boilerplate spans of one file: [(start, end, kind, count)] sorted by start, never overlapping.
    kind: include (count: include or import lines), check (count: check statements), log (count: print
    statements), blank_comment (count: lines; runs of at least MIN_RUN). stmts: the statements rows of the
    file as (idx, symbol_id, start_line, end_line, kind, parent_idx); empty when the file has none."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    n = len(lines)
    lang = _boilerplate_lang(path, language)
    cl = _code_lines(path, lines)
    taken = [None] * (n + 2)
    spans = []

    def claim(a, b, kind, count):
        spans.append((a, b, kind, count))
        for i in range(a, b + 1):
            taken[i] = kind

    def free(a, b):
        return all(taken[i] is None for i in range(a, b + 1))

    # include blocks: includes with blank or comment-only lines between them
    rx = INCLUDE_BY_LANG[lang]
    i = 1
    while i <= n:
        if cl[i - 1] is False and rx.match(lines[i - 1]):
            j = _include_end(lines, i, lang)
            last, cnt = j, 1
            while j < n:
                j += 1
                s = lines[j - 1]
                if cl[j - 1] is False and rx.match(s):
                    j = _include_end(lines, j, lang)
                    last, cnt = j, cnt + 1
                elif cl[j - 1] is False:
                    break
            claim(i, last, "include", cnt)
            i = last + 1
        else:
            i += 1

    # statements by first line; the text of each
    by_start = {}
    for idx, sym, a, b, kind, par in sorted(stmts, key=lambda r: (r[2], -r[3])):
        by_start.setdefault(a, []).append((idx, sym, a, b, kind, par))
    logrx = LOG_BY_LANG[lang]

    def call_spans(rx_list, kinds=("call", "expr", "macro", "decl", "assign")):
        out = []
        for a, group in by_start.items():
            for idx, sym, _, b, kind, par in group:
                if kind in kinds and any(r.match(_join(lines, a, b)) for r in rx_list):
                    out.append((a, b, idx, sym))
                    break
        return out

    # log: print statements; an if on rank 0 whose body is only prints is one span (C/C++)
    logs = call_spans([logrx])
    if not stmts:  # no statements for the file: scan lines
        if lang == "rs":
            logs, k = [], 1
            while k <= n:
                if cl[k - 1] is False and logrx.match(lines[k - 1].strip()):
                    end = _rs_macro_end(lines, k)
                    logs.append((k, end, None, None))
                    k = end + 1
                else:
                    k += 1
        else:
            logs = [(i, i, None, None) for i in range(1, n + 1) if cl[i - 1] is False and logrx.match(lines[i - 1].strip())]
    children = {}
    for idx, sym, a, b, kind, par in stmts:
        if par is not None:
            children.setdefault((sym, par), []).append((idx, a, b))
    log_by_id = {(sym, idx): (a, b) for a, b, idx, sym in logs}
    wrappers = []
    if lang == "cpp":
        for a, group in by_start.items():
            for idx, sym, _, b, kind, par in group:
                head = _join(lines, a, a)
                if kind == "if" and RANK0_IF.match(head) and (sym, idx) not in log_by_id:
                    kids = children.get((sym, idx), [])
                    if kids and all((sym, k) in log_by_id for k, _, _ in kids):
                        wrappers.append((a, b, len(kids), idx, sym))
    inside = set()
    for a, b, cnt, idx, sym in wrappers:
        for k, _, _ in children[(sym, idx)]:
            inside.add((sym, k))
    log_items = [(a, b, 1) for a, b, idx, sym in logs if (sym, idx) not in inside and free(a, b)]
    log_items += [(a, b, cnt) for a, b, cnt, idx, sym in wrappers if free(a, b)]
    log_items = [x for x in log_items if free(x[0], x[1])]
    for a, b, cnt in _merge(log_items, cl):
        claim(a, b, "log", cnt)

    # check: C/C++ error checks or Rust assertion macros
    chk_rxs = CHECK_BY_LANG.get(lang)
    if chk_rxs:
        chk = call_spans(chk_rxs)
        if not stmts and lang == "rs":
            chk, k = [], 1
            while k <= n:
                if cl[k - 1] is False and CHECK_RS.match(lines[k - 1].strip()):
                    end = _rs_macro_end(lines, k)
                    chk.append((k, end, None, None))
                    k = end + 1
                else:
                    k += 1
        elif not stmts and lang == "swift":
            chk = [(i, i, None, None) for i in range(1, n + 1)
                   if cl[i - 1] is False and any(r.match(lines[i - 1].strip()) for r in chk_rxs)]
        items = [(a, b, 1) for a, b, _, _ in chk]
        if lang == "cpp":
            for a, group in by_start.items():
                for idx, sym, _, b, kind, par in group:
                    if kind == "if" and b - a + 1 <= CHECK_IF_MAX_LINES and CHECK_IF.match(_join(lines, a, a)):
                        items.append((a, b, 1))
        items = [x for x in items if free(x[0], x[1])]
        # keep the outermost of nested items
        items.sort(key=lambda x: (x[0], -x[1]))
        outer = []
        for a, b, c in items:
            if outer and a <= outer[-1][1]:
                continue
            outer.append((a, b, c))
        for a, b, cnt in _merge(outer, cl):
            if free(a, b):
                claim(a, b, "check", cnt)

    # blank and comment-only runs
    i = 1
    while i <= n:
        if cl[i - 1] and taken[i] is None:
            j = i
            while j < n and cl[j] and taken[j + 1] is None:
                j += 1
            if j - i + 1 >= MIN_RUN:
                claim(i, j, "blank_comment", j - i + 1)
            i = j + 1
        else:
            i += 1
    return sorted(spans)


# ------------------------------------------------------------------------------------------------
# the database


def _j(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def write_readability(db, cid, files, content, knowledge_dir, math_dir, log=lambda m: None):
    """Fill symbol_math, glossary, glossary_matches and boilerplate. files: {path: row with id and text} of
    the indexed files; content: the knowledge content (lantern.knowledge.load). Returns the row counts and
    the unmatched identifiers."""
    from lantern import knowledge as K

    text_of = lambda p: files[p]["text"] if p in files else None
    counts = {}
    unmatched = []
    if math_dir and os.path.isdir(math_dir):
        rows, problems = parse_codemaps(math_dir, set(files), text_of)
        db.executemany("INSERT INTO symbol_math (path, sec_path, label, identifier, short, code, role, math, "
                       "symbol_cell, paired, meaning, found, tex_file, seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [(r["path"], r["sec_path"], r["label"], r["identifier"], r["short"], r["code"], r["role"],
                         r["math"], r["symbol_cell"], r["paired"], r["meaning"], r["found"], r["tex_file"], r["seq"])
                        for r in rows])
        db.executemany("INSERT INTO symbol_math_problems VALUES (?,?,?,?,?)", problems)
        unmatched = [(r["path"], r["identifier"], r["found"]) for r in rows if r["found"] in FOUND_BAD]
        for p, ident, why in unmatched:
            log(f"codemap: {ident} does not occur in {p}" if why == "none" else f"codemap: {ident}: no indexed file {p}")
        counts["symbol_math"] = len(rows)
    else:
        counts["symbol_math"] = 0

    g = load_glossary(knowledge_dir) if knowledge_dir else None
    terms = (g or {}).get("terms") or []
    for i, t in enumerate(terms):
        db.execute("INSERT INTO glossary VALUES (?,?,?,?,?,?,?,?,?)",
                   ("glossary:" + t["id"], t["id"], i, t["term"], _j([list(a) for a in term_aliases(t)]),
                    t.get("plain") or "", t.get("label"), t.get("symbol"),
                    _j({k: v for k, v in t.items() if k != K.PROV})))
        p = t.get(K.PROV) or {}
        gb = p.get("generated_by") or {}
        r = p.get("reviewed") or {}
        extra = {k: v for k, v in p.items() if k not in ("generated_by", "inputs", "reviewed")}
        db.execute("INSERT INTO provenance VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("glossary:" + t["id"], "glossary", gb.get("model"), gb.get("prompt") or gb.get("skill"),
                    gb.get("version"), gb.get("date"), _j(p.get("inputs") or {}), r.get("by"), r.get("date"),
                    _j(extra) if extra else None))
    compiled = compile_glossary(g)
    mrows = []
    if compiled:
        for kind, target, item in K.items(content) + folder_items(knowledge_dir):
            mrows += match_item(target, item, compiled)
    db.executemany("INSERT INTO glossary_matches VALUES (?,?,?,?,?,?)", mrows)
    counts["glossary"], counts["glossary_matches"] = len(terms), len(mrows)
    counts["folders"] = write_folders(db, knowledge_dir, sorted(files))
    counts["mentions"] = write_mentions(db, cid, content, knowledge_dir, files, mrows, log)

    stm = {}
    for r in db.execute("SELECT file_id, idx, symbol_id, start_line, end_line, kind, parent_idx FROM statements "
                        "WHERE commit_id=?", (cid,)):
        stm.setdefault(r[0], []).append(tuple(r[1:]))
    brows = []
    for path, f in sorted(files.items()):
        if f["text"]:
            try:
                flang = f["language"]
            except (KeyError, IndexError):
                flang = None
            for a, b, kind, n in classify_boilerplate(path, f["text"], stm.get(f["id"], []), flang):
                brows.append((path, a, b, kind, n))
    db.executemany("INSERT INTO boilerplate VALUES (?,?,?,?,?)", brows)
    counts["boilerplate"] = len(brows)
    return counts, unmatched


# ------------------------------------------------------------------------------------------------
# 4. folders: docs/lantern/folders.json, one entry per folder (path, title, summary, description)


def load_folders(knowledge_dir):
    """The folders dict, or None when the knowledge directory has none."""
    p = os.path.join(knowledge_dir, FOLDERS_FILE) if knowledge_dir else None
    if not p or not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def folder_dirs(paths):
    """Every folder that holds an indexed file, directly or below it ('.' for the top)."""
    out = {"."}
    for p in paths:
        parts = p.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.add("/".join(parts[:i]))
    return out


def check_folders(fd, paths):
    """Errors in a folders dict against the indexed file paths: every folder with indexed files has an
    entry, and no entry names a folder without them."""
    errs = []
    if not isinstance(fd, dict) or not isinstance(fd.get("folders"), list):
        return ["folders: expected {format: 1, folders: [...]}"]
    have = {}
    for i, x in enumerate(fd["folders"]):
        if not isinstance(x, dict) or not isinstance(x.get("path"), str):
            errs.append(f"folders #{i}: no path")
            continue
        if x["path"] in have:
            errs.append(f"folders {x['path']}: duplicate")
        have[x["path"]] = x
        for k in ("title", "summary"):
            if not isinstance(x.get(k), str) or not x[k].strip():
                errs.append(f"folders {x['path']}: no {k}")
        if not isinstance(x.get("provenance"), dict) or not (x["provenance"].get("generated_by") or {}).get("model"):
            errs.append(f"folders {x['path']}: no provenance")
    dirs = folder_dirs(paths)
    for d in sorted(dirs - set(have)):
        errs.append(f"folders: no entry for {d}/ (it holds indexed files)")
    for d in sorted(set(have) - dirs):
        errs.append(f"folders: {d}/ holds no indexed file")
    text = json.dumps(fd, ensure_ascii=False)
    if chr(0x2014) in text or chr(0x2013) in text:
        errs.append("folders: em or en dash present")
    return errs


def write_folders(db, knowledge_dir, paths):
    """Fill the folders table (and their provenance); a folder without an entry gets none here, the page
    falls back to its path and counts."""
    fd = load_folders(knowledge_dir) or {}
    rows = 0
    for x in fd.get("folders") or []:
        if not isinstance(x, dict) or not x.get("path"):
            continue
        db.execute("INSERT OR REPLACE INTO folders VALUES (?,?,?,?,?)",
                   (x["path"], x.get("title") or "", x.get("summary") or "", x.get("description") or "",
                    _j({k: v for k, v in x.items() if k != "provenance"})))
        p = x.get("provenance") or {}
        gb = p.get("generated_by") or {}
        r = p.get("reviewed") or {}
        db.execute("INSERT INTO provenance VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("folder:" + x["path"], "folder", gb.get("model"), gb.get("prompt") or gb.get("skill"),
                    gb.get("version"), gb.get("date"), _j(p.get("inputs") or {}), r.get("by"), r.get("date"), None))
        rows += 1
    return rows


def folder_items(knowledge_dir):
    """The folder entries as knowledge items [(kind, target, item)], for the glossary and mentions."""
    fd = load_folders(knowledge_dir) or {}
    return [("folder", "folder:" + x["path"], x) for x in fd.get("folders") or [] if isinstance(x, dict) and x.get("path")]


# ------------------------------------------------------------------------------------------------
# 5. mentions: names of items that have a page, found in the written text


CODE_LIKE = re.compile(r"_|[a-z][A-Z]|\d|::|\.")
BLOCK_KINDS = ("concept", "layer", "folder")


def mention_catalogue(content, folders, paths, syms):
    """[(text, ref, kind, scope)]: the names the text may mention. ref: concept:<id>, layer:<id>,
    folder:<path>, file:<path>, symbol:<db id>; kind: block or code; scope: None (anywhere) or the one
    file whose items may use the name. Ambiguous names are left out and returned in a list."""
    cands = defaultdict(set)
    scoped = []
    for c in content.get("concepts") or []:
        if c.get("id") and " " in (c.get("title") or ""):
            cands[c["title"]].add(("concept:" + c["id"], "block"))
    for l in content.get("layers") or []:
        if l.get("id") and " " in (l.get("title") or ""):
            cands[l["title"]].add(("layer:" + l["id"], "block"))
    for x in folders:
        if x.get("path") and x["path"] != "." and " " in (x.get("title") or ""):
            cands[x["title"]].add(("folder:" + x["path"], "block"))
        if "/" in (x.get("path") or ""):
            cands[x["path"] + "/"].add(("folder:" + x["path"], "code"))
    bases = defaultdict(list)
    for p in paths:
        cands[p].add(("file:" + p, "code"))
        bases[p.rsplit("/", 1)[-1]].append(p)
    for b, ps in bases.items():
        if len(ps) == 1 and "." in b and b not in cands:
            cands[b].add(("file:" + ps[0], "code"))
    by_short = defaultdict(list)
    for sid, name, q, kind, path in syms:
        if kind in ("namespace", "enumerator", "field", "variable", "macro"):
            continue
        if "::" in q or "." in q:
            cands[q].add(("symbol:%d" % sid, "code"))
        if CODE_LIKE.search(name) and len(name) >= 4:
            by_short[name].append((sid, path))
    for name, hits in by_short.items():
        if len(hits) == 1 and name not in cands:
            cands[name].add(("symbol:%d" % hits[0][0], "code"))
        else:
            per = defaultdict(list)
            for sid, path in hits:
                per[path].append(sid)
            for path, ids in per.items():
                if len(ids) == 1:
                    scoped.append((name, "symbol:%d" % ids[0], "code", path))
    out, ambiguous = [], []
    for text, refs in cands.items():
        refs = {r for r in refs}
        if len({r[0] for r in refs}) == 1:
            r = sorted(refs)[0]
            out.append((text, r[0], r[1], None))
        else:
            ambiguous.append((text, len(refs)))
    return out + scoped, ambiguous


def _name_regex(text):
    return re.compile(r"(?<![A-Za-z0-9_/.:])" + re.escape(text) + r"(?![A-Za-z0-9_/]|::|\.[A-Za-z0-9_])")


def compile_mentions(cat):
    """[(regex, ref, kind, scope, len, text)] longest names first. A block name of three words or more also
    matches in another case ('the solve the eigenproblem stage'); shorter ones only as written."""
    out = []
    for t, r, k, s in sorted(cat, key=lambda x: -len(x[0])):
        rx = _name_regex(t)
        if k == "block" and len(t.split()) >= 3:
            rx = re.compile(rx.pattern, re.I)
        out.append((rx, r, k, s, len(t), t))
    return out


LINK = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")


def item_file(target):
    """The file a knowledge item belongs to (file:, region:, symbol:), else None."""
    if target.startswith("file:"):
        return target[5:]
    if target.startswith("region:"):
        return target[7:].rsplit(":", 1)[0]
    if target.startswith("symbol:") and "@" in target:
        return target.rsplit("@", 1)[1]
    return None


WORD = re.compile(r"[A-Za-z0-9_]+")


def mention_index(compiled):
    """A token lookup over the compiled names: {first word, lower case: [entry index]}, plus the indexes of names
    that do not start with a word character (scanned whole). A name can only match where a word starts that
    equals its first word, so each text is read once instead of once per name."""
    by_word, rest = defaultdict(list), []
    for i, e in enumerate(compiled):
        m = WORD.match(e[5])
        if m:
            by_word[m.group(0).lower()].append(i)
        else:
            rest.append(i)
    return by_word, rest


def match_mentions(target, item, compiled, blocked_by_field, index=None):
    """Rows (target, field, offset, length, ref, kind, text): every non-overlapping occurrence, longest
    first, outside code spans, math, [[links]] and glossary matches; existing [[id]] links too (kind
    link). An item does not mention itself. Candidates come from a token lookup (mention_index); the longest
    name wins an overlap, as when each name was matched in turn."""
    rows = []
    own = item_file(target)
    by_word, rest = index or mention_index(compiled)

    def usable(i):
        ref, scope = compiled[i][1], compiled[i][3]
        if scope is not None and scope != own:
            return False
        return not (ref == target or (ref.startswith("file:") and ref[5:] == own and target.startswith("file:")))
    for field, text in item_text_fields(item):
        taken = [(m.start(), m.end()) for m in MASK.finditer(text)] + list(blocked_by_field.get(field, []))
        for m in LINK.finditer(text):
            rows.append((target, field, utf16(text, m.start()), utf16(text, m.end()) - utf16(text, m.start()),
                         m.group(1).strip(), "link", m.group(0)))
        cand = []
        for w in WORD.finditer(text):
            for i in by_word.get(w.group(0).lower(), ()):
                if usable(i):
                    m = compiled[i][0].match(text, w.start())
                    if m:
                        cand.append((i, m.start(), m.end()))
        for i in rest:
            if usable(i):
                cand += [(i, m.start(), m.end()) for m in compiled[i][0].finditer(text)]
        for i, a, b in sorted(cand):  # entry order is longest first, then left to right
            if any(a < y and x < b for x, y in taken):
                continue
            taken.append((a, b))
            ref, kind = compiled[i][1], compiled[i][2]
            rows.append((target, field, utf16(text, a), utf16(text, b) - utf16(text, a), ref, kind, text[a:b]))
    return rows


def write_mentions(db, cid, content, knowledge_dir, files, glossary_rows, log=lambda m: None):
    """Fill mentions and mention_ambiguous; returns the row count."""
    from lantern import knowledge as K
    folders = [x for _, _, x in folder_items(knowledge_dir)]
    syms = [(r[0], r[1], r[2], r[3], r[4]) for r in db.execute(
        "SELECT s.id, s.name, s.qualified_name, s.kind, f.path FROM symbols s JOIN files f ON f.id = s.file_id "
        "WHERE s.commit_id=? AND s.is_defined=1", (cid,))]
    cat, ambiguous = mention_catalogue(content, folders, sorted(files), syms)
    compiled = compile_mentions(cat)
    gblock = defaultdict(lambda: defaultdict(list))
    for target, field, tid, off, ln, txt in glossary_rows:
        gblock[target][field].append((off, off + ln))  # UTF-16 offsets; equal to str offsets for BMP text
    rows, index = [], mention_index(compiled)
    for kind, target, item in K.items(content) + folder_items(knowledge_dir):
        gen = ((item.get(K.PROV) or {}).get("generated_by") or {}).get("model") or ""
        if kind == "region" and (item.get("kind") == "auto" or str(gen).startswith("lantern")):
            continue  # Lantern's own generated text links nothing
        rows += match_mentions(target, item, compiled, gblock.get(target, {}), index)
    db.executemany("INSERT INTO mentions VALUES (?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO mention_ambiguous VALUES (?,?)", ambiguous)
    log(f"mentions: {len(rows)} in the text, {len(ambiguous)} ambiguous names left as text")
    return len(rows)
