"""docs/: document sections with anchors and dates, the file paths and code names documents mention
(resolved against the repository and the index, or not), LaTeX labels with their text, code lines that
cite a label, symbol tables, and the project's records (decisions, reviews) with what each names."""

import datetime
import os
import re

from lantern import comments
from lantern.globs import match_any
from lantern.prepare.util import git, read_text, sha256_bytes, write_json, write_jsonl

# ---------------------------------------------------------------------------------------------
# which files are documents, and their kind

KIND_BY_EXT = {".md": "markdown", ".markdown": "markdown", ".rst": "rst", ".adoc": "asciidoc", ".tex": "latex"}


def doc_kind(path):
    return KIND_BY_EXT.get(os.path.splitext(path)[1].lower(), "text")


def document_paths(tracked, s):
    return [p for p in tracked if match_any(p, s["documents"]) and not match_any(p, s["documents_exclude"])]


# ---------------------------------------------------------------------------------------------
# sections

def slug(title, seen):
    """GitHub-style anchor: lower case, punctuation dropped, spaces to hyphens, repeats numbered."""
    a = re.sub(r"[^\w\- ]", "", title.strip().lower()).replace(" ", "-")
    a = a or "section"
    n = seen.get(a, 0)
    seen[a] = n + 1
    return a if n == 0 else f"{a}-{n}"


def _brace_group(s, i):
    """The text of the {...} group that opens at s[i], and the index after it; (None, i) if none."""
    if i >= len(s) or s[i] != "{":
        return None, i
    depth = 0
    for j in range(i, len(s)):
        c = s[j]
        if c == "\\":
            continue
        if c == "{" and (j == 0 or s[j - 1] != "\\"):
            depth += 1
        elif c == "}" and s[j - 1] != "\\":
            depth -= 1
            if depth == 0:
                return s[i + 1:j], j + 1
    return None, i


def strip_tex_comments(text):
    """The text with every % comment blanked (same length, so offsets and lines stay)."""
    out = []
    for line in text.split("\n"):
        m = re.search(r"(?<!\\)%", line)
        out.append(line if not m else line[:m.start()] + " " * (len(line) - m.start()))
    return "\n".join(out)


def tex_plain(s):
    """LaTeX title text without commands: \\texttt{x} -> x, ~ -> space."""
    s = re.sub(r"\\[a-zA-Z]+\*?(\[[^\]]*\])?", "", s or "")
    return re.sub(r"\s+", " ", s.replace("{", "").replace("}", "").replace("~", " ")).strip()


TEX_LEVELS = {"part": 0, "chapter": 1, "section": 2, "subsection": 3, "subsubsection": 4, "paragraph": 5}


def sections(path, text):
    """[{anchor, title, level, line, end_line}] in order; text before the first heading is a section
    with an empty anchor when it holds anything."""
    kind = doc_kind(path)
    lines = text.split("\n")
    heads = []  # (line, level, title, anchor or None)
    if kind == "markdown":
        fence = None
        front = 0  # YAML front matter opening on line 1 ends at the next --- or ... line
        if lines and lines[0].strip() == "---":
            front = next((i for i in range(2, len(lines) + 1) if lines[i - 1].strip() in ("---", "...")), 0)
        for i, ln in enumerate(lines, 1):
            if i <= front:
                continue
            m = re.match(r"^\s{0,3}(`{3,}|~{3,})", ln)
            if m:
                if fence is None:
                    fence = m.group(1)[0]
                elif m.group(1)[0] == fence:
                    fence = None
                continue
            if fence:
                continue
            m = re.match(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$", ln)
            if m:
                heads.append((i, len(m.group(1)), m.group(2), None))
            elif i > 1 and lines[i - 2].strip() and re.match(r"^\s{0,3}(=+|-+)\s*$", ln) \
                    and not re.match(r"^\s{0,3}([-*_]\s*){3,}$", lines[i - 2]) and not heads_at(heads, i - 1):
                heads.append((i - 1, 1 if ln.strip()[0] == "=" else 2, lines[i - 2].strip(), None))
    elif kind == "rst":
        chars = []
        for i in range(1, len(lines)):
            ln, prev = lines[i], lines[i - 1]
            if prev.strip() and re.match(r"^([=\-~^\"'`#*+.:_])\1{2,}\s*$", ln) and len(ln.rstrip()) >= len(prev.rstrip()):
                c = ln.strip()[0]
                if c not in chars:
                    chars.append(c)
                heads.append((i, chars.index(c) + 1, prev.strip(), None))
    elif kind == "latex":
        s = strip_tex_comments(text)
        starts = [0]
        for m in re.finditer("\n", s):
            starts.append(m.end())
        for m in re.finditer(r"\\(part|chapter|section|subsection|subsubsection|paragraph)\*?\s*(\[[^\]]*\])?\s*(?=\{)", s):
            title, after = _brace_group(s, m.end())
            if title is None:
                continue
            lab = re.match(r"\s*\\label\{([^}]*)\}", s[after:after + 300])
            line = _line_of(starts, m.start())
            heads.append((line, TEX_LEVELS[m.group(1)], tex_plain(title), lab.group(1) if lab else None))
    elif kind == "asciidoc":
        for i, ln in enumerate(lines, 1):
            m = re.match(r"^(={1,6})\s+(.*\S)\s*$", ln)
            if m:
                heads.append((i, len(m.group(1)), m.group(2), None))
    heads.sort(key=lambda h: h[0])
    out, seen = [], {}
    first = heads[0][0] if heads else len(lines) + 1
    if any(x.strip() for x in lines[:first - 1]):
        out.append({"anchor": "", "title": "", "level": 0, "line": 1, "end_line": first - 1})
    for k, (line, level, title, anchor) in enumerate(heads):
        end = heads[k + 1][0] - 1 if k + 1 < len(heads) else len(lines)
        out.append({"anchor": anchor or slug(title, seen), "title": title, "level": level, "line": line, "end_line": end})
    return out


def heads_at(heads, line):
    return any(h[0] == line for h in heads)


def _line_of(starts, offset):
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def section_at(secs, line):
    a = ""
    for sc in secs:
        if sc["line"] <= line:
            a = sc["anchor"]
        else:
            break
    return a


def blame_dates(repo, path):
    """{line: 'YYYY-MM-DD'} of the committed text (author time, UTC); {} when git cannot say."""
    out = git(repo, "blame", "--porcelain", "HEAD", "--", path)
    if not out:
        return {}
    times, dates, cur = {}, {}, None
    for ln in out.split("\n"):
        m = re.match(r"^([0-9a-f]{40}) \d+ (\d+)", ln)
        if m:
            cur = (m.group(1), int(m.group(2)))
            continue
        if ln.startswith("author-time ") and cur:
            times[cur[0]] = int(ln.split()[1])
        elif ln.startswith("\t") and cur:
            t = times.get(cur[0])
            if t is not None:
                dates[cur[1]] = datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")
    return dates


# ---------------------------------------------------------------------------------------------
# mentions: file paths and code names

KEYWORDS = set("""
alignas alignof and asm auto bool break case catch char char8_t char16_t char32_t class const consteval constexpr
constinit const_cast continue co_await co_return co_yield decltype default delete do double dynamic_cast else enum
explicit export extern false float for friend goto if inline int long mutable namespace new noexcept not nullptr
operator or private protected public register reinterpret_cast requires return short signed sizeof static
static_assert static_cast struct switch template this thread_local throw true try typedef typeid typename union
unsigned using virtual void volatile wchar_t while xor size_t int8_t int16_t int32_t int64_t uint8_t uint16_t
uint32_t uint64_t
False None True as assert async await def del elif except finally from global import in is lambda nonlocal pass
raise with yield self cls str dict list tuple set print len range
func fn impl trait let var defer chan interface protocol guard actor package implements extends typeof readonly
undefined nil extension typealias subscript mutating
""".split())

RUST_PRELUDE = frozenset({"Result", "String", "Vec", "Option", "Box", "Arc", "Some", "None", "Ok", "Err"})

NAME = r"[A-Za-z_~][A-Za-z0-9_]*(?:(?:::|\.|->)~?[A-Za-z_][A-Za-z0-9_]*)*"
NAME_RE = re.compile(NAME)
CALL_RE = re.compile(r"^(" + NAME + r")\s*(?:\(.*\))?\s*;?$")
URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+")


class Resolver:
    """Resolves paths against the repository's files and names against the index's symbols."""

    def __init__(self, tracked, ix, s):
        self.tracked = set(tracked)
        self.indexed = set(ix.file_by_path) if ix else set()
        self.dirs = set()
        for p in tracked:
            parts = p.split("/")[:-1]
            for k in range(1, len(parts) + 1):
                self.dirs.add("/".join(parts[:k]))
        self.by_base = {}
        for p in tracked:
            self.by_base.setdefault(p.rsplit("/", 1)[-1], []).append(p)
        self.by_stem, self.by_suffix, self.dir_suffix = {}, {}, {}
        for b, ps in self.by_base.items():
            if "." in b.strip("."):
                self.by_stem.setdefault(b.rsplit(".", 1)[0], []).extend(ps)
        for p in tracked:  # every tail of a path after a slash: lookups by suffix without a scan
            for i in [i for i, ch in enumerate(p) if ch == "/"]:
                self.by_suffix.setdefault(p[i + 1:], []).append(p)
        for x in self.dirs:
            for i in [i for i, ch in enumerate(x) if ch == "/"]:
                self.dir_suffix.setdefault(x[i + 1:], []).append(x)
        exts = {os.path.splitext(p)[1][1:] for p in tracked if "." in p.rsplit("/", 1)[-1]}
        exts = sorted((e for e in exts if e and re.fullmatch(r"[A-Za-z0-9+]{1,8}", e)), key=lambda e: (-len(e), e))
        ext_alt = "|".join(re.escape(e) for e in exts) or "cpp"
        self.ext_re = re.compile(r"\.(?:" + ext_alt + r")$")
        self.path_re = re.compile(r"(?<![\w/.\-@])((?:\.{1,2}/)*(?:[\w.\-+]+/)+[\w.\-+]*|[\w\-+][\w.\-+]*\.(?:"
                                  + ext_alt + r"))(?![\w/])")
        self.by_qname, self.by_name = {}, {}
        if ix:
            for sym in ix.symbols.values():
                self.by_qname.setdefault(sym["qualified_name"], []).append(sym)
                self.by_name.setdefault(sym["name"], []).append(sym)
        self.qnames = sorted(self.by_qname)
        self.tails = {}  # every tail of a qualified name after :: or a dot, to the names in sorted order
        for q in self.qnames:
            for m in re.finditer(r"::|\.", q):
                self.tails.setdefault(q[m.end():], []).append(q)
        # every part of every qualified name, at any depth: a Class::member whose first part is a project class
        # nested in a namespace (Store in proj::Store) is the project's, not another library's
        self.scopes = {part for q in self.qnames for part in re.split(r"::|\.", q) if part}
        self.external = list(s.get("external_prefixes", []))
        self.labels = set()  # labels of the LaTeX notes and label tables: a name that is a label is not code
        self.has_rust = bool(ix and any(f.get("language") == "rust" for f in ix.files.values()))

    def path(self, text, doc_dir):
        """(target, how, candidates): how is file, folder, suffix, name, ambiguous or None."""
        p = text.rstrip(".,;:)")
        if p.startswith("./"):
            p = p[2:]
        if doc_dir is not None and (text.startswith("../") or text.startswith("./")):
            q = os.path.normpath(os.path.join(doc_dir, text)).replace(os.sep, "/")
            if q in self.tracked:
                return q, "file", []
            if q.rstrip("/") in self.dirs:
                return q.rstrip("/"), "folder", []
        p = p.lstrip("./") if p.startswith("../") else p
        if p in self.tracked:
            return p, "file", []
        if p.rstrip("/") in self.dirs:
            return p.rstrip("/"), "folder", []
        if "/" in p:
            c = sorted(self.by_suffix.get(p, []))
            if len(c) == 1:
                return c[0], "suffix", []
            if c:
                return None, "ambiguous", c[:5]
            c = sorted(self.dir_suffix.get(p.rstrip("/"), []))
            if len(c) == 1:
                return c[0], "folder", []
            return None, None, []
        c = sorted(self.by_base.get(p, []))
        if len(c) == 1:
            return c[0], "name", []
        if c:
            return None, "ambiguous", c[:5]
        return None, None, []

    def name(self, cand):
        """(how, qualified names): how is qualified, suffix, name, last part, file, external or None."""
        if any(cand.startswith(x) for x in self.external):
            return "external", []
        if cand in self.labels:
            return "label", []
        norm = cand.replace("->", "::")
        hits = self.by_qname.get(norm) or self.by_qname.get(cand)
        if hits:
            return "qualified", sorted({h["qualified_name"] for h in hits})
        if "::" in norm or "." in norm:
            tail = self.tails.get(norm, [])
            if tail:
                return "suffix", tail
        hits = self.by_name.get(cand)
        if hits:
            return "name", sorted({h["qualified_name"] for h in hits})
        first = re.split(r"::|\.|->", norm)[0]
        if "::" in norm and first and first not in self.scopes:
            return "external", []  # a first part that is no indexed name at any depth: another library
        last = re.split(r"::|\.|->", norm)[-1]
        if last != cand and self.by_name.get(last):
            return "last part", sorted({h["qualified_name"] for h in self.by_name[last]})
        if cand in self.by_base or cand in self.by_stem:
            return "file", sorted(self.by_base.get(cand, []) or self.by_stem[cand])
        if "." in norm and not self.ext_re.search(cand) and first and first not in self.scopes:
            return "external", []
        return None, []


def code_spans(kind, line, code_macros):
    """The code spans of one line: (start, text)."""
    out = []
    if kind in ("markdown", "rst", "asciidoc", "text"):
        for m in re.finditer(r"(`+)(.+?)\1", line):
            out.append((m.start(2), m.group(2).strip()))
    if kind == "latex":
        for m in re.finditer(r"\\(" + "|".join(re.escape(c) for c in code_macros) + r")\*?(?=\{)", line):
            i = m.end()
            while i < len(line) and line[i] == "{":
                body, j = _brace_group(line, i)
                if body is None:
                    break
                out.append((i + 1, body.replace("\\_", "_").replace("\\&", "&").replace("\\#", "#").strip()))
                i = j
        for m in re.finditer(r"\\verb\*?(.)(.+?)\1", line):
            out.append((m.start(2), m.group(2)))
    return out


def names_in_span(span):
    span = span.strip()
    m = CALL_RE.match(span)
    if m:
        return [m.group(1)]
    return [m.group(0) for m in re.finditer(r"(?<![\w\-=])" + NAME, span)
            if "::" in m.group(0) or "_" in m.group(0).strip("_") or "->" in m.group(0)]


def plain_names(line):
    """Names outside code spans that can only be code: scoped (a::b), called (f()), or snake_case."""
    out = []
    for m in re.finditer(r"(?<![\w./\-`])(" + NAME + r")(\(\))?(?![\w`])", line):
        t = m.group(1)
        if "::" in t or m.group(2) or (re.search(r"[a-z]_[a-z]", t) and "." not in t):
            out.append(t)
    return out


def mentions(path, kind, text, secs, res, code_macros):
    """Path and name mentions of one document: rows sorted by line."""
    doc_dir = os.path.dirname(path)
    rows = []
    lines = text.split("\n")
    if kind == "latex":
        lines = strip_tex_comments(text).split("\n")
    fence = False
    for no, raw in enumerate(lines, 1):
        if kind == "markdown" and re.match(r"^\s{0,3}(`{3,}|~{3,})", raw):
            fence = not fence
            continue
        line = URL_RE.sub(lambda m: " " * len(m.group(0)), raw)
        pline = line
        if kind == "latex":  # escaped characters, and no paths inside math
            line = re.sub(r"\\([_#&%$])", r"\1", line)
            pline = re.sub(r"(?<!\\)\$[^$]*\$|\\\(.*?\\\)", lambda m: " " * len(m.group(0)), line)
        anchor = section_at(secs, no)
        seen = set()
        for m in res.path_re.finditer(pline):
            t = m.group(1).rstrip(".,;:")
            if t.startswith("http") or re.fullmatch(r"[\d.]+", t) or t.count("/") == 0 and not res.ext_re.search(t):
                continue
            target, how, cands = res.path(t, doc_dir)
            if target is None and not res.ext_re.search(t.rstrip("/")) and not t.startswith(("./", "../")) \
                    and t.rstrip("/").count("/") < 2:
                continue  # "and/or", "TCP/IP", "1/2": words and fractions, not paths
            if target is None and ("." in t.split("/")[0] and not t.startswith(".") or ".." in t.lstrip("./")):
                continue  # host names (example.com/x) and ranges (a..c)
            key = ("path", t)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"doc": path, "line": no, "section": anchor, "kind": "path", "text": t, "how": how,
                         "target": target, "candidates": cands,
                         "indexed": bool(target and target in res.indexed)})
        names = []
        spans = code_spans(kind, line, code_macros)
        for _, sp in spans:
            if res.path_re.fullmatch(sp) and res.ext_re.search(sp):
                continue  # a path, counted above
            names += names_in_span(sp)
        if kind in ("markdown", "rst", "asciidoc", "text") and not fence:
            names += plain_names(re.sub(r"(`+).+?\1", lambda m: " " * len(m.group(0)), line))
        for t in names:
            t = t.strip(".")
            if not t or t in KEYWORDS or len(t) < 2 or res.ext_re.search(t):
                continue
            if res.has_rust and t in RUST_PRELUDE and t not in res.by_name:
                continue
            key = ("name", t)
            if key in seen:
                continue
            seen.add(key)
            how, q = res.name(t)
            rows.append({"doc": path, "line": no, "section": anchor, "kind": "name", "text": t, "how": how,
                         "resolves": how not in (None, "external", "label"), "symbols": q[:5], "symbol_count": len(q)})
    return rows


# ---------------------------------------------------------------------------------------------
# LaTeX labels, equations, code tags

MATH_ENVS = ("equation", "align", "gather", "multline", "eqnarray", "flalign", "alignat", "displaymath", "math",
             "subequations")


def tex_labels(path, text, secs):
    s = strip_tex_comments(text)
    starts = [0] + [m.end() for m in re.finditer("\n", s)]
    envs = []  # (start, end, env, body_start)
    for m in re.finditer(r"\\begin\{(" + "|".join(MATH_ENVS) + r")(\*?)\}", s):
        env = m.group(1) + m.group(2)
        e = s.find("\\end{" + env + "}", m.end())
        if e >= 0:
            envs.append((m.start(), e, env, m.end()))
    other = {}
    for m in re.finditer(r"\\begin\{(figure|table|theorem|lemma|definition|proposition|algorithm|listing)\*?\}", s):
        e = s.find("\\end{" + m.group(1), m.end())
        other[m.start()] = (e, m.group(1))
    sec_labels = {sc["anchor"] for sc in secs}
    out = []
    for m in re.finditer(r"\\label\{([^}]*)\}", s):
        lab, at = m.group(1).strip(), m.start()
        line = _line_of(starts, at)
        row = {"label": lab, "path": path, "line": line, "section": section_at(secs, line)}
        inner = [e for e in envs if e[0] < at < e[1]]
        if inner:
            st, en, env, bs = min(inner, key=lambda e: e[1] - e[0])
            body = s[bs:en]
            # the row of an aligned environment that holds the label
            rows = re.split(r"\\\\(?:\[[^\]]*\])?", body)
            off = at - bs
            acc, rowtext = 0, body
            for r in rows:
                if acc <= off <= acc + len(r):
                    rowtext = r
                    break
                acc += len(r) + 2
            clean = lambda t: re.sub(r"\s+", " ", re.sub(r"\\label\{[^}]*\}|\\(no)?tag\*?\{[^}]*\}|\\nonumber", "", t)).strip()
            row.update({"kind": "equation", "env": env, "text": clean(body)[:4000],
                        "row": clean(rowtext)[:2000] if len(rows) > 1 and env.rstrip("*") in
                        ("align", "eqnarray", "gather", "flalign", "alignat", "multline") else None})
        elif lab in sec_labels:
            row.update({"kind": "section", "env": None, "text": None, "row": None})
        else:
            fig = [(k, v) for k, v in other.items() if k < at < v[0]]
            row.update({"kind": fig[0][1][1] if fig else "other", "env": None, "text": None, "row": None})
        out.append(row)
    return out


def anchors_table(repo, path):
    """Rows of the [math] anchors_file, read by the parser lantern build-db uses (build.read_anchors), with the
    line each row is on."""
    from lantern.build import read_anchors

    lines = (read_text(repo, path) or "").split("\n")
    out, at = [], 0
    for r in read_anchors(os.path.join(repo, path)):
        if r["label"].startswith("#") or (r["label"], r["file"]) == ("label", "file"):
            continue  # a comment line, or the header line after a comment
        while at < len(lines) and lines[at].split("\t")[0] != r["label"]:
            at += 1
        at += 1
        out.append({"label": r["label"], "symbol": ",".join(r["symbols"]) or "-", "file": r["file"], "note": r["note"],
                    "_table": path, "_line": at if at <= len(lines) else None})
    return out




def code_tags(ix, labels):
    """Lines of indexed files whose comments name a label of the documents: [{path, line, label}]."""
    if not labels:
        return []
    out = []
    for f in sorted(ix.files.values(), key=lambda f: f["path"]):
        lines = f["text"].split("\n")
        kinds = comments.scan(lines, f["path"])
        for no, ln in enumerate(lines, 1):
            text = ln if kinds[no - 1] == "comment" else comments.comment_text(ln, f["path"])
            if not text:
                continue
            for t in re.findall(r"[\w.:\-/]+", text):
                t = t.rstrip(".:")
                if t in labels:
                    out.append({"path": f["path"], "line": no, "label": t, "label_kind": labels[t]})
    return out


# ---------------------------------------------------------------------------------------------
# records

def find_records(docs, s):
    """{path: id} of the record documents: the [prepare] records globs, else every document in a folder
    where three or more documents carry an id at the start of the file name and the ids are distinct."""
    pat = re.compile(s["record_pattern"])
    if s["records"]:
        out = {}
        for p in docs:
            if match_any(p, s["records"]):
                m = pat.match(p.rsplit("/", 1)[-1])
                out[p] = m.group(1) if m else os.path.splitext(p.rsplit("/", 1)[-1])[0]
        return out
    by_dir = {}
    for p in docs:
        m = pat.match(p.rsplit("/", 1)[-1])
        if m:
            by_dir.setdefault(p.rsplit("/", 1)[0] if "/" in p else "", []).append((p, m.group(1)))
    out = {}
    for d, items in by_dir.items():
        ids = [i for _, i in items]
        if len(items) >= 3 and len(set(ids)) == len(ids):
            out.update(dict(items))
    return out


def record_field(text, name):
    m = re.search(r"(?im)^\W{0,4}" + name + r"\W{0,4}:\W{0,4}\s*(.+?)\s*$", text)
    return m.group(1).strip("*_ ") if m else None


# ---------------------------------------------------------------------------------------------

def build(repo, out_dir, tracked, ix, cfg, s, history, log):
    """Write docs/ and return what history/ and the digest need."""
    d = os.path.join(out_dir, "docs")
    docs = document_paths(tracked, s)
    res = Resolver(tracked, ix, s)
    code_macros = sorted(set(s.get("code_macros", [])) | {(cfg.math or {}).get("code_macro", "code")})
    authority = s["authority"]
    doc_rows, sec_rows, men_rows, label_rows = [], [], [], []
    texts = {}
    for p in docs:
        text = read_text(repo, p)
        if text is not None:
            texts[p] = (text, doc_kind(p), sections(p, text))
            if texts[p][1] == "latex":
                label_rows += tex_labels(p, text, texts[p][2])
    # symbol tables: the [math] anchors file wherever it sits next to LaTeX notes
    anchors_name = (cfg.math or {}).get("anchors_file", "anchors.tsv")
    tex_dirs = sorted({os.path.dirname(p) for p in docs if doc_kind(p) == "latex"})
    anchor_rows = []
    for td in tex_dirs:
        ap = (td + "/" if td else "") + anchors_name
        if ap in tracked:
            anchor_rows += anchors_table(repo, ap)
    labels = {r["label"]: r["kind"] for r in label_rows}
    for r in anchor_rows:
        lab = r.get("label")
        if lab and lab not in labels:
            labels[lab] = "table"
    res.labels = set(labels)
    for p, (text, kind, secs) in texts.items():
        modified = bool(history["modified"].get(p))
        dates = blame_dates(repo, p) if s["section_dates"] and not modified and p in history["committed"] else {}
        for sc in secs:
            ds = [dates[i] for i in range(sc["line"], sc["end_line"] + 1) if i in dates]
            sec_rows.append({"doc": p, **sc, "date": max(ds) if ds else None})
        fl = history["file_dates"].get(p, {})
        auth = next((i for i, g in enumerate(authority) if match_any(p, [g])), None)
        doc_rows.append({"path": p, "kind": kind, "lines": text.count("\n") + 1, "sections": len(secs),
                         "sha256": sha256_bytes(text.encode("utf-8")),
                         "first_date": fl.get("first"), "last_date": fl.get("last"), "modified": modified,
                         "authority": auth, "title": next((sc["title"] for sc in secs if sc["title"]), None)})
        men_rows += mentions(p, kind, text, secs, res, code_macros)
    tags = code_tags(ix, {k: v for k, v in labels.items() if re.search(r"[^A-Za-z0-9]", k)}) if ix else []

    recs = find_records(docs, s)
    rec_rows, by_doc = [], {}
    for m in men_rows:
        by_doc.setdefault(m["doc"], []).append(m)
    for p, rid in sorted(recs.items(), key=lambda kv: (kv[1], kv[0])):
        text = read_text(repo, p) or ""
        mine = by_doc.get(p, [])
        rec_rows.append({
            "id": rid, "path": p,
            "title": next((r["title"] for r in doc_rows if r["path"] == p), None),
            "date": record_field(text, "date") or history["file_dates"].get(p, {}).get("first"),
            "status": record_field(text, "status"),
            "files": sorted({m["target"] for m in mine if m["kind"] == "path" and m["target"]}),
            "symbols": sorted({q for m in mine if m["kind"] == "name" and m["how"] in ("qualified", "suffix", "name")
                               for q in m["symbols"]}),
        })

    # aggregated: every path and every name, with where it is mentioned
    paths, names = {}, {}
    for m in men_rows:
        tgt = paths if m["kind"] == "path" else names
        k = m["text"]
        e = tgt.setdefault(k, {"text": k, "mentions": 0, "docs": set(), "at": []})
        e["mentions"] += 1
        e["docs"].add(m["doc"])
        if len(e["at"]) < 5:
            e["at"].append(f"{m['doc']}:{m['line']}")  # where to read the mention (docs/mentions.jsonl has all)
        if m["kind"] == "path":
            e.update({"how": m["how"], "target": m["target"], "candidates": m["candidates"], "indexed": m["indexed"]})
        else:
            e.update({"how": m["how"], "resolves": m["resolves"], "symbols": m["symbols"],
                      "symbol_count": m["symbol_count"]})
    for e in list(paths.values()) + list(names.values()):
        e["docs"] = sorted(e["docs"])

    write_json(os.path.join(d, "documents.json"), doc_rows)
    write_jsonl(os.path.join(d, "sections.jsonl"), sec_rows)
    write_jsonl(os.path.join(d, "mentions.jsonl"), men_rows)
    write_json(os.path.join(d, "paths.json"), sorted(paths.values(), key=lambda e: e["text"]))
    write_json(os.path.join(d, "names.json"), sorted(names.values(), key=lambda e: e["text"]))
    write_jsonl(os.path.join(d, "labels.jsonl"), label_rows)
    write_jsonl(os.path.join(d, "symbol_tables.jsonl"), anchor_rows)
    write_jsonl(os.path.join(d, "code_tags.jsonl"), tags)
    write_json(os.path.join(d, "records.json"), rec_rows)
    log(f"docs: {len(doc_rows)} documents, {len(sec_rows)} sections, {len(paths)} paths, {len(names)} names "
        f"({sum(1 for e in names.values() if not e['resolves'] and e['how'] != 'external')} unresolved), "
        f"{len(label_rows)} labels, {len(tags)} code tags, {len(rec_rows)} records")
    return {"documents": doc_rows, "sections": sec_rows, "mentions": men_rows, "paths": paths, "names": names,
            "labels": label_rows, "tags": tags, "records": rec_rows, "anchor_rows": anchor_rows}
