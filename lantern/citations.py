"""One resolver for the citations of docs/knowledge-agent-instructions.md section 9, used by lantern check,
build-db and build (the page's links) and lantern checks.

A citation is the text inside [[...]] (without |shown text):
  name           a qualified name defined in one file; a partly qualified name (Class::method) that is the
                 end of exactly one qualified name; a concept, layer, file, folder or equation label; a test
                 case's name
  name@path      a symbol (qualified or plain name) or a test case of that file
  path:a-b       lines of an indexed file
  calls:name, called-by:name, eq:label, doc:path#anchor, record:id, commit:hash
A plain name that only one symbol has resolves with short=True: the page links it, the checks ask for the
qualified name.
"""

import os
import re
from collections import namedtuple

CIT = re.compile(r"\[\[([^\[\]]+?)\]\]")
LINES = re.compile(r"^(.+):(\d+)(?:-(\d+))?$")
Ref = namedtuple("Ref", "kind target ok why short")


def _ref(kind, target=None, ok=True, why="", short=False):
    return Ref(kind, target, ok, why, short)


def body_of(text):
    """The citation without its |shown text."""
    return text.split("|")[0].strip()


NOT_LINES = ("calls:", "called-by:", "eq:", "doc:", "record:", "commit:")
TEXT_FIELDS = ("plain", "label", "title", "why", "limits", "summary", "description", "analogy")  # with citations


def line_citations(text, is_file=None):
    """[(match, path, a, b)] of the line citations [[path:a-b]] in text, parsed as the resolver parses them. A
    path counts when is_file(path) says it is a tracked file, or when it looks like one (holds / or .), so a
    citation of a deleted file is still one and a label such as [[sec:2]] is not."""
    out = []
    for m in CIT.finditer(text or ""):
        b = body_of(m.group(1))
        lm = LINES.match(b)
        if lm and not b.startswith(NOT_LINES):
            p, a = lm.group(1).strip(), int(lm.group(2))
            if (is_file and is_file(p)) or "/" in p or "." in p:
                out.append((m, p, a, int(lm.group(3) or a)))
    return out


def cite_key(path, a, b):
    """The provenance.inputs key of a line citation's record (cite_record)."""
    return f"cite:{path}:{a}-{b}"


class TextLines(list):
    """A file's lines, with the window hashes the citation checks look up, computed once per length."""

    def windows(self, n):
        """({sha256 of lines i..i+n-1: [i]}, {sha256 of the same with one line of context each side: [i]})."""
        win = self.__dict__.setdefault("_win", {})
        if n not in win:
            core, ctx = {}, {}
            for i in range(1, len(self) - n + 2):
                core.setdefault(_sha(self, i, i + n - 1), []).append(i)
                ctx.setdefault(_ctx_sha(self, i, i + n - 1), []).append(i)
            win[n] = core, ctx
        return win[n]


def text_lines(raw):
    """A file's lines with the line endings normalised (bytes or str)."""
    s = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    return TextLines(s.replace("\r\n", "\n").replace("\r", "\n").split("\n"))


def _sha(lines, a, b):
    import hashlib

    return hashlib.sha256("\n".join(lines[a - 1:b]).encode()).hexdigest()


def _ctx_sha(lines, a, b):
    """The sha256 of lines a..b with one line of context each side; at the file's start and end a marker
    stands for the missing neighbour, so a window at the start, the end or the middle never match each other."""
    import hashlib

    seq = ([CTX_START] if a == 1 else [lines[a - 2]]) + list(lines[a - 1:b]) + ([CTX_END] if b == len(lines) else [lines[b]])
    return hashlib.sha256("\n".join(seq).encode()).hexdigest()


CTX_START, CTX_END, CITE_FORMAT = "\0start of file", "\0end of file", "c2"
CITE_TEXT = "cite-text"  # provenance.inputs key: sha256 of the item's text fields at the last stamp
CITE_OWN = "cite-own"  # provenance.inputs key: JSON list of the range keys whose records were their citations' own then
CITE_OK = "cite-ok"  # provenance.inputs key: JSON list of those of them whose citations were ok then
CITE_FILE = "cite-file:"  # provenance.inputs key prefix: + path, the sha256 of that file at the last stamp


def cite_text_sha(item):
    """The sha256 of an item's text fields (TEXT_FIELDS, in order), for the CITE_TEXT record."""
    import hashlib
    import json

    return hashlib.sha256(json.dumps([[f, item[f]] for f in TEXT_FIELDS if isinstance(item.get(f), str)]).encode()).hexdigest()


def cite_positions(item, is_file=None):
    """[(field, match, path, a, b, key)] of an item's line citations in text order (TEXT_FIELDS in order, then
    position in the field)."""
    out = []
    for f in TEXT_FIELDS:
        if isinstance(item.get(f), str):
            out += [(f, m, p, a, b, cite_key(p, a, b)) for m, p, a, b in line_citations(item[f], is_file)]
    return out


def read_cited(repo, path):
    """(the file's lines (text_lines), the sha256 of its bytes), or (None, None) when it cannot be read."""
    import hashlib

    try:
        with open(os.path.join(repo, path), "rb") as f:
            raw = f.read()
    except OSError:
        return None, None
    return text_lines(raw), hashlib.sha256(raw).hexdigest()


def _key_list(inputs, name):
    import json

    try:
        v = json.loads(inputs.get(name) or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def cite_owner(item, inputs, key, path, file_sha):
    """(own, suggest) for the record at a citation's range (key): is it that citation's own, and may a place be
    suggested from it. Own when the item's text is what it was at the last stamp (CITE_TEXT) and stamp took
    the record as its citation's own then (CITE_OWN): the citations are the same ones, so the record is
    theirs, and a place may be suggested. Own also when the cited file is byte for byte what it was at the
    last stamp (CITE_FILE) and the record at this range was ok then (CITE_OK): the record is then exactly what
    stamp would record now, whoever it was made for. Otherwise a record at the range may be another
    citation's: never taken as this one's."""
    if inputs.get(CITE_TEXT) == cite_text_sha(item) and key in _key_list(inputs, CITE_OWN):
        return True, True
    return bool(file_sha) and inputs.get(CITE_FILE + path) == file_sha and key in _key_list(inputs, CITE_OK), False


def cite_check(lines, path, a, b, inputs, key, own, suggest):
    """cite_status, with a record that cite_owner does not take as the citation's own reported."""
    rec = inputs.get(key)
    if rec and not own and rec.split()[:1] == [CITE_FORMAT] and CITE_OWN not in inputs:
        return "changed", None, ("the record is from an earlier lantern: check the citation, then delete its record "
                                 "and run lantern stamp")
    if rec and not own and rec.split()[:1] == [CITE_FORMAT]:
        return "changed", None, (f"the record at {path}:{a}-{b} cannot be taken as this citation's: the item's "
                                 f"text changed since stamp, and {path} changed or the record was not ok then, so "
                                 "it may be another citation's: check the citation against the current file; if it "
                                 f"is right, delete its record {key}, otherwise fix it; then run lantern stamp")
    return cite_status(lines, path, a, b, rec, suggest)


def _places(lines, n, core, ctx):
    if not isinstance(lines, TextLines):
        lines = TextLines(lines)
    c, x = lines.windows(n)
    return c.get(core, []), x.get(ctx, [])


def cite_record(lines, a, b):
    """The record of a line citation, five fields joined by spaces: the format (CITE_FORMAT), the sha256 of
    the cited lines with one line of context on each side (a marker at the file's ends, _ctx_sha), the sha256
    of the cited lines alone, and how many places in the file match each; None outside the file."""
    if not (1 <= a <= b <= len(lines)):
        return None
    ctx, core = _ctx_sha(lines, a, b), _sha(lines, a, b)
    wins, full = _places(lines, b - a + 1, core, ctx)
    return f"{CITE_FORMAT} {ctx} {core} {len(full)} {len(wins)}"


def cite_places(lines, a, b):
    """The other starts where the cited lines with their context occur (for stamp's log)."""
    rec = cite_record(lines, a, b)
    ctx, core = rec.split()[1:3]
    return [i for i in _places(lines, b - a + 1, core, ctx)[1] if i != a]


def cite_status(lines, path, a, b, rec, suggest=False):
    """What a line citation's record says about it in the current file: (state, where, why). Citations are
    never moved by Lantern; anything but "ok" is reported for the agent to fix. "ok": the cited lines with
    their neighbours occurred exactly once when recorded and occur exactly once now, at the cited lines.
    "norecord": no record. Otherwise "changed": why says what, and where is a suggested place when there
    is one (the agent checks it, edits the citation, and runs lantern stamp). A place is suggested only
    when suggest is true (cite_owner): when the item's text changed since stamp, the record at this range
    may be another citation's, so the agent is told to check the citation against the file instead."""
    if lines is None:
        return "changed", None, f"{path} is not in the repository"
    if not rec:
        return "norecord", None, "no record of the cited text: check it against the current file, then run lantern stamp"
    fix = f"fix the citation (or, when it is right, delete its record {cite_key(path, a, b)}), then run lantern stamp"
    f = rec.split()
    if len(f) != 5 or f[0] != CITE_FORMAT:
        return "changed", None, f"the record is from an earlier lantern: check the citation, then delete its record and run lantern stamp"
    ctx, core, then = f[1], f[2], int(f[3])
    n = b - a + 1
    wins, full = _places(lines, n, core, ctx)
    if then == 1 and full == [a]:
        return "ok", None, ""
    if then == 1 and not suggest:
        return "changed", None, (f"the lines at {path}:{a}-{b} are not the ones recorded for this range, and the "
                                 "item's text changed since it was stamped, so the record may be another "
                                 f"citation's: check the citation against the current file; if it is right, "
                                 f"delete its record {cite_key(path, a, b)}, otherwise fix it; then run lantern stamp")
    if then == 1 and len(full) == 1:
        i = full[0]
        return "changed", (i, i + n - 1), (f"the cited lines with their neighbours are now at {path}:{i}-{i + n - 1}: "
                                           "check it, change the citation, then run lantern stamp")
    if then != 1:
        return "changed", None, (f"the cited lines with their neighbours occurred {then} times when recorded, so the "
                                 "citation cannot be checked: cite a range that occurs once, then run lantern stamp")
    if full:
        i = min(full, key=lambda x: (abs(x - a), x))
        return "changed", (i, i + n - 1), f"the cited lines occur {len(full)} times (nearest: {path}:{i}-{i + n - 1}): {fix}"
    if wins:
        i = min(wins, key=lambda x: (abs(x - a), x))
        return "changed", (i, i + n - 1), (f"the lines around the cited text changed (the text is at {path}:{i}-{i + n - 1}"
                                           + (f" and {len(wins) - 1} more places" if len(wins) > 1 else "") + f"): {fix}")
    return "changed", None, f"the cited text is no longer in the file (changed or deleted): {fix}"


MEMBER_KINDS = ("method", "constructor", "destructor", "conversion", "method_template")  # one overload set per name


class Resolver:
    def __init__(self, symbols, files, labels=(), concepts=(), layers=(), cases=(), docs=None, records=None,
                 commits=None, documented=None):
        """symbols: [(id, qualified name, name, path, defined[, kind])]; files: {path: line count or None};
        cases: [(name, path)]; docs: {document path: set of anchors}, or None when unknown (then doc
        citations are not checked), likewise records (a set) and commits (a function hash -> bool);
        documented: the symbol ids a plain name may resolve to (None: all)."""
        self.sym = {}
        self.by_q, self.by_name, self.tails = {}, {}, {}
        self.kind = {}
        for sid, q, name, path, defined, *kind in symbols:
            self.sym[sid] = (q, name, path, bool(defined))
            self.kind[sid] = kind[0] if kind else None
            self.by_q.setdefault(q, []).append(sid)
            if documented is None or sid in documented:
                self.by_name.setdefault(name, []).append(sid)
            for m in re.finditer(r"::|\.", q or ""):
                self.tails.setdefault(q[m.end():], set()).add(q)
        self.files = dict(files)
        self.dirs = set()
        for p in self.files:
            parts = p.split("/")[:-1]
            for k in range(1, len(parts) + 1):
                self.dirs.add("/".join(parts[:k]))
        self.labels = set(labels)
        self.concepts, self.layers = set(concepts), set(layers)
        self.cases = {}
        for name, path in cases:
            self.cases.setdefault(name, set()).add(path)
        self.docs, self.records, self.commits = docs, records, commits

    def path_of(self, sid):
        return self.sym[sid][2]

    def qualified(self, sid):
        return self.sym[sid][0]

    def _one_file(self, sids):
        """The definitions among sids if they all sit in one file, or if they are one overload set of class
        members (one qualified name, member kinds) in any number of files, such as a header and its source
        file (the coverage rule takes the same set as one); else None."""
        defined = [s for s in sids if self.sym[s][3]] or list(sids)
        if len({self.sym[s][2] for s in defined}) == 1:
            return defined
        if len({self.sym[s][0] for s in sids}) == 1 and all(self.kind.get(s) in MEMBER_KINDS for s in sids):
            return sorted(defined, key=lambda s: (self.sym[s][2], s))
        return None

    def symbols(self, name):
        """Symbol ids a name names: qualified, name@path, or the end of exactly one qualified name."""
        if "@" in name:
            n, p = name.rsplit("@", 1)
            return sorted({s for s in self.by_q.get(n, []) + self.by_name.get(n, []) + [
                s for q in self.tails.get(n, ()) for s in self.by_q[q]] if self.sym[s][2] == p})
        if name in self.by_q:
            return self.by_q[name]
        tails = self.tails.get(name, ())
        if ("::" in name or "." in name) and len(tails) == 1:
            return self.by_q[next(iter(tails))]
        return []

    def resolve(self, text):
        b = body_of(text)
        for pre in ("calls:", "called-by:"):
            if b.startswith(pre):
                n = b[len(pre):].strip()
                sids = self.symbols(n)
                if sids:
                    return _ref(pre[:-1], sids)
                plain = self.by_name.get(n, [])
                if len({self.sym[s][0] for s in plain}) == 1:
                    return _ref(pre[:-1], plain, True, "a plain name: write the qualified name", short=True)
                if plain:
                    return _ref(pre[:-1], plain, False, "a plain name of several symbols: write the qualified name")
                return _ref(pre[:-1], [], False, "name not in the index")
        if b.startswith("eq:"):
            return _ref("eq", b[3:], b[3:] in self.labels, "label not in the notes")
        if b.startswith("doc:"):
            d, _, a = b[4:].partition("#")
            if self.docs is None:
                return _ref("doc", (d, a), True, "not checked: documents unknown")
            ok = d in self.docs and (not a or a in self.docs[d])
            return _ref("doc", (d, a), ok, "" if ok else "no such document section")
        if b.startswith("record:"):
            if self.records is None:
                return _ref("record", b[7:], True, "not checked: records unknown")
            return _ref("record", b[7:], b[7:] in self.records, "no such record")
        if b.startswith("commit:"):
            h = b[7:]
            if self.commits is None:
                return _ref("commit", h, True, "not checked: history unknown")
            ok = len(h) >= 7 and bool(self.commits(h))
            return _ref("commit", h, ok, "" if ok else "no such commit")
        m = LINES.match(b)
        if m and m.group(1) in self.files:
            p, a, z = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
            n = self.files[p]
            ok = 1 <= a <= z and (n is None or z <= n)
            return _ref("lines", (p, a, z), ok, "" if ok else f"lines {a}-{z} outside 1-{n}")
        if b in self.concepts:
            return _ref("concept", b)
        if b in self.layers:
            return _ref("layer", b)
        if b in self.files:
            return _ref("file", b)
        if b.rstrip("/") in self.dirs and (b.endswith("/") or "/" in b):
            return _ref("folder", b.rstrip("/"))
        if b in self.labels:
            return _ref("label", b)
        if "@" in b:
            n, p = b.rsplit("@", 1)
            if p in self.cases.get(n, ()):
                return _ref("case", (n, p))
            sids = self.symbols(b)
            return _ref("symbol", sids, bool(sids), "" if sids else "no such symbol in that file")
        q = b[:-2] if b.endswith("()") else b
        sids = self.symbols(q)
        if sids:
            one = self._one_file(sids)
            return _ref("symbol", one or sids, bool(one), "" if one else "defined in several files: use name@path")
        if q in self.cases:
            ps = sorted(self.cases[q])
            return _ref("case", (q, ps[0]), len(ps) == 1, "" if len(ps) == 1 else "a test case of several files: use name@path")
        if b in self.dirs:
            return _ref("folder", b)
        short = self.by_name.get(q, [])
        one = self._one_file(short) if short else None
        if one and len({self.sym[s][0] for s in one}) == 1:
            return _ref("symbol", one, True, "a plain name: write the qualified name", short=True)
        if short:
            return _ref("symbol", short, False, "a plain name of several symbols: write the qualified name")
        return _ref("symbol", [], False, "resolves to nothing")


def lines_outside(ref, extents):
    """The rule both lantern check and lantern checks crosscheck apply to a line citation in a symbol note: when it
    cites the symbol's own file, it must overlap the symbol's lines. extents: [(path, first, last)] of the note's
    symbol. Returns why it fails, or None."""
    if ref.kind != "lines" or not ref.ok:
        return None
    p, a, z = ref.target
    same = [(s, e) for q, s, e in extents if q == p and s and e]
    if same and not any(s <= z and a <= e for s, e in same):
        return f"lines {a}-{z} do not overlap the symbol's lines ({', '.join(f'{s}-{e}' for s, e in same)})"
    return None


def repo_sources(repo, cfg):
    """(docs, records, commits) of a repository for the doc:, record: and commit: citations, read the way
    lantern prepare reads them; (None, None, None) without the repository."""
    if not repo or not os.path.isdir(repo):
        return None, None, None
    from lantern.prepare import documents
    from lantern.prepare.util import git, read_text, settings, tracked_files

    s = settings(cfg)
    tracked = tracked_files(repo, cfg)
    docs = {}
    paths = documents.document_paths(tracked, s)
    for p in paths:
        text = read_text(repo, p)
        if text is not None:
            docs[p] = {sc["anchor"] for sc in documents.sections(p, text)}
    records = set(documents.find_records(paths, s).values())
    cache = {}

    def commits(h):
        if h not in cache:
            out = git(repo, "rev-parse", "--verify", "--quiet", h + "^{commit}")
            cache[h] = bool(out and out.strip())
        return cache[h]
    return docs, records, commits


def index_case_rows(ix, cfg):
    """The test cases of an index (lantern.prepare.util.IndexView) with their lines, read the way lantern
    prepare writes tests/cases.jsonl: [{name, path, line, end_line, ...}]."""
    from lantern.prepare.testcases import cases_of
    from lantern.prepare.util import is_test_path, settings

    s = settings(cfg)
    fact_fids = {ft["file_id"] for ft in ix.facts("test_case") if ft["file_id"] is not None}
    out = []
    for f in ix.files.values():
        if not is_test_path(f["path"], s) and f["id"] not in fact_fids:
            continue
        for c in cases_of(ix, f, s):
            c.pop("_callee_keys", None)
            out.append(c)
    return sorted(out, key=lambda c: (c["name"], c["path"], c["line"]))


def index_cases(ix, cfg):
    """[(name, path)] of the test cases in an index, as in tests/cases.jsonl."""
    return sorted((c["name"], c["path"]) for c in index_case_rows(ix, cfg))


def case_of_key(key, entry, rows):
    """The test case a symbol-note key names (name or name@path; entry's file breaks a tie), as its row of
    tests/cases.jsonl (path, line, end_line), or None when it names no case or several."""
    name, _, at = key.partition("@")
    path = at or (entry or {}).get("file")
    hits = [c for c in rows if c["name"] == name and (not path or c["path"] == path)]
    return hits[0] if len(hits) == 1 else None


def index_resolver(index_path, cfg, repo=None, labels=(), content=None):
    """A Resolver over an index database and a repository (lantern check)."""
    from lantern.prepare.util import IndexView

    ix = IndexView(index_path)
    syms = [(sid, s["qualified_name"], s["name"], ix.sym_path(sid), s["is_defined"], s["kind"])
            for sid, s in ix.symbols.items()]
    files = {f["path"]: f["line_count"] for f in ix.files.values()}
    docs, records, commits = repo_sources(repo, cfg)
    content = content or {}
    r = Resolver(syms, files, labels, [c.get("id") for c in content.get("concepts") or []],
                 [x.get("id") for x in content.get("layers") or []], index_cases(ix, cfg), docs, records, commits)
    r.ix = ix
    return r
