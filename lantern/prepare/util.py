"""Shared helpers for lantern prepare: settings, deterministic JSON, hashes, git, the index view."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess

from lantern.globs import match_any
from lantern.kinds import FUNCTION_KINDS, TYPE_KINDS  # noqa: F401

# [prepare] in lantern.toml. Every key is optional; these defaults suit any project (README).
DEFAULTS = {
    # documents: files read as documents (globs), minus documents_exclude
    "documents": ["*.md", "*.markdown", "*.rst", "*.adoc", "*.tex",
                  "README", "README.txt", "NEWS", "NEWS.txt", "TODO", "TODO.txt", "CHANGES", "CHANGES.txt",
                  "CHANGELOG", "CHANGELOG.txt", "HISTORY", "HISTORY.txt"],
    "documents_exclude": ["CMakeLists.txt", "LICENSE*", "COPYING*", "requirements*.txt"],
    # the order of authority of documents (globs, first is highest); unmatched documents get none
    "authority": [],
    # records (decisions, reviews): globs; empty means found from file names that carry an id
    "records": [],
    "record_pattern": r"^(\d{3,})[-_ .]",  # an id at the start of a file name
    "section_dates": True,  # date each document section by git blame of its lines
    # code names in documents: LaTeX macros whose arguments are code (with [math] code_macro), and
    # prefixes of names that belong to other libraries (reported as external, not as drift)
    "code_macros": ["texttt", "lstinline"],
    "external_prefixes": ["std::", "core::", "alloc::"],
    # history: a commit is a mass commit when it touches more than mass_commit_files files or more than
    # mass_commit_fraction of the tracked files (section 2), but never at MASS_COMMIT_FLOOR files or fewer
    "mass_commit_files": 50,
    "mass_commit_fraction": 0.2,
    # tests & auxiliary non-production paths (docs scripts, benchmarks, examples, verification, tooling)
    "tests": ["test/**", "**/test/**", "tests/**", "**/tests/**", "Tests/**", "**/Tests/**",
              "testing/**", "**/testing/**", "__tests__/**", "**/__tests__/**",
              "*_test.*", "*_tests.*", "test_*.*", "*_unittest.*",
              "*Tests.swift", "*Test.swift", "*Test.java", "*Tests.java",
              "*.test.*", "*.spec.*",
              "*testutil*", "*test_util*", "*testhelper*", "*test_helper*"],  # helpers of the tests count as tests
    "auxiliary": ["docs/**", "doc/**", "examples/**", "**/examples/**", "example/**", "benchmarks/**", "bench/**",
                  "benches/**", "**/benches/**", "verification/**", "scripts/**", "tools/**"],
    "test_macros": ["TEST_CASE", "TEST_CASE_METHOD", "TEMPLATE_TEST_CASE", "SCENARIO", "TEST", "TEST_F",
                    "TEST_P", "TYPED_TEST", "TYPED_TEST_P", "BOOST_AUTO_TEST_CASE", "BOOST_FIXTURE_TEST_CASE"],
    # skeleton
    "entry_points": [],  # qualified names of extra entry points (callbacks a framework calls, ...)
    "runpath_depth": 4,
    "runpath_lines": 400,  # longest run path written per entry point
    "large_subtree": 25,  # a run path node that reaches this many functions is marked large
    "long_function_lines": 80,
    "registration_calls": [r"register\w*", r"\w*SetFunction", r"connect", r"\w*[Cc]allback\w*",
                           r"subscribe\w*", r"add_?[Ll]istener"],
    # evidence
    "edge_weights": {"calls": 1.0, "includes": 0.5, "uses": 0.25, "coupling": 0.5},
    "hubs": [],  # globs of files always treated as utility hubs
    "not_hubs": [],  # globs of files never treated as hubs
    "hub_fan_in_fraction": 0.25,  # a hub is used by at least this fraction of the files ...
    "hub_min_fan_in": 6,  # ... and by at least this many files ...
    "hub_max_fan_out": 3,  # ... and itself uses at most this many files (test files count for neither)
    "coupling_min": 2,  # least number of shared commits for a coupled pair
    # build
    "build_dir": "",  # default: the directory of the compile commands
    # digest
    "digest_tokens": 20000,
}

HEADER_EXTS = {"h", "hh", "hpp", "hxx", "h++", "inl", "ipp", "tpp", "cuh"}  # C and C++ headers
CHARS_PER_TOKEN = 4  # token estimates: characters / 4
MASS_COMMIT_FLOOR = 20  # a commit of this many files or fewer is never a mass commit, in a small repository too


def settings(cfg):
    s = json.loads(json.dumps(DEFAULTS))
    given = dict(getattr(cfg, "prepare", {}) or {})
    unknown = set(given) - set(s)
    if unknown:
        raise SystemExit(f"lantern.toml [prepare]: unknown keys {sorted(unknown)}")
    for k, v in given.items():
        if isinstance(s[k], dict):
            s[k].update(v)
        else:
            s[k] = v
    return s


def tokens(text):
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _round(v):
    if isinstance(v, float):
        return round(v, 6)
    if isinstance(v, dict):
        return {k: _round(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_round(x) for x in v]
    return v


def dumps(value):
    return json.dumps(_round(value), sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def write_json(path, value):
    write_text(path, dumps(value))


def write_jsonl(path, rows):
    write_text(path, "".join(json.dumps(_round(r), sort_keys=True, ensure_ascii=False) + "\n" for r in rows))


def write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_json(value):
    return sha256_bytes(json.dumps(_round(value), sort_keys=True, ensure_ascii=False).encode())


def tree_hashes(root, sub):
    """{relative path: sha256} of every file under root/sub (or the one file root/sub)."""
    base = os.path.join(root, sub)
    if os.path.isfile(base):
        return {sub: sha256_file(base)}
    out = {}
    for d, dirs, names in os.walk(base):
        dirs.sort()
        for n in sorted(names):
            p = os.path.join(d, n)
            out[os.path.relpath(p, root).replace(os.sep, "/")] = sha256_file(p)
    return out


def git(repo, *args, check=False):
    try:
        out = subprocess.run(["git", "-C", repo, *args], capture_output=True, check=check)
    except OSError:
        return None
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", "replace")


def tracked_files(repo, cfg):
    """Every file git knows (tracked plus untracked, not ignored) that the config does not exclude."""
    out = git(repo, "ls-files", "-z")
    if out is None:
        paths = []
        for d, dirs, names in os.walk(repo):
            dirs[:] = sorted(x for x in dirs if not x.startswith(".")
                             and not os.path.isfile(os.path.join(d, x, "CACHEDIR.TAG")))
            for n in names:
                paths.append(os.path.relpath(os.path.join(d, n), repo).replace(os.sep, "/"))
    else:
        paths = [p for p in (out + (git(repo, "ls-files", "-z", "--others", "--exclude-standard") or "")).split("\0") if p]
    paths = drop_packages(repo, paths)
    return sorted(p for p in set(paths) if not cfg.excluded(p) and os.path.isfile(os.path.join(repo, p)))


def drop_packages(repo, paths):
    """The paths without the files of any folder that holds a lantern prepare package (a MANIFEST.json of
    format lantern-prepare): a package inside the repository is never read as its input."""
    dirs = []
    for p in paths:
        if p == "MANIFEST.json" or p.endswith("/MANIFEST.json"):
            try:
                with open(os.path.join(repo, p), encoding="utf-8") as f:
                    if str(json.load(f).get("format", "")).startswith("lantern-prepare"):
                        dirs.append(p[:-len("MANIFEST.json")])
            except (OSError, ValueError, AttributeError):
                pass
    return [p for p in paths if not any(p.startswith(d) for d in dirs)] if dirs else list(paths)


def read_text(repo, path):
    try:
        with open(os.path.join(repo, path), "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return None


def declaration_sites(ix):
    """{symbol id: [(file id, line)]} of each symbol's declarations other than its own extent (a prototype in a
    header, a forward declaration), from the index's occurrences; cached on ix."""
    if getattr(ix, "_decl_sites", None) is None:
        out = {}
        for sid, fid, line in ix.db.execute("SELECT symbol_id, file_id, start_line FROM occurrences WHERE "
                                            "role='declaration' AND commit_id=? ORDER BY file_id, start_line", (ix.cid,)):
            s = ix.symbols.get(sid)
            if s is not None and not (fid == s["file_id"] and (s["start_line"] or 0) <= line <= (s["end_line"] or 0)):
                out.setdefault(sid, []).append((fid, line))
        ix._decl_sites = out
    return ix._decl_sites


def symbol_comment(ix, sid):
    """The comment evidence of a symbol (lantern.comments.evidence) with the file it is in: looked up at the
    symbol's own first line, then at each other declaration (a header prototype that holds the doc comment).
    A doc-form comment wins over a plain one. {"kind", "lines", "text", "file"}."""
    from lantern import comments

    s = ix.symbols[sid]
    own = (s["file_id"], min([x for x in (s["start_line"], s["name_line"]) if x] or [0]), True)
    found = []
    for fid, line, is_own in [own] + [(f, ln, False) for f, ln in declaration_sites(ix).get(sid, [])]:
        f = ix.files.get(fid)
        if f is None or not line:
            continue
        if "_lines" not in f:
            f["_lines"] = (f.get("text") or "").split("\n")
        if "_blocks" not in f:
            f["_blocks"] = (
                {b: (a, b, t) for a, b, t in comments.blocks(f["_lines"], f["path"])}
                if comments.spec(f["path"])
                else {}
            )
        first = line if is_own else comments.declaration_start(f["_lines"], line, f["path"])
        ev = comments.evidence(f["_lines"], first, f["path"], comment_blocks=f["_blocks"])
        if ev["kind"] != "none":
            found.append(dict(ev, file=f["path"]))
            if ev["kind"] == "doc-form":
                return found[-1]
    return found[0] if found else {"kind": "none", "lines": None, "text": None, "file": None}


def is_test_path(path, s):
    return match_any(path, s["tests"])


def is_auxiliary_path(path, s=None):
    """True when path sits in a non-production auxiliary area (docs, benchmarks, verification, examples, tools)."""
    pats = (s or DEFAULTS).get("auxiliary", DEFAULTS["auxiliary"])
    return bool(pats) and match_any(path, pats)


def test_pattern(path, s):
    """The first [prepare] tests pattern that matches path, or None."""
    from lantern.globs import compile_glob

    return next((p for p in s["tests"] if compile_glob(p).match(path)), None)


# A generated-file marker: a line of the first ten that starts (after comment markers) with a tool banner
# ("Generated by protoc", "This file was automatically generated", "Autogenerated", "Code generated ... "),
# or carries DO NOT EDIT in capitals or the @generated tag. Prose that mentions generation is no marker.
GENERATED_MARK = re.compile(r"^[\s/*#;!%<>(-]*(?i:(?:this (?:file|code) (?:is|was|has been) )?(?:auto(?:matically)?[- ]?)?"
                            r"generated (?:by|from|with|using)\b|auto-?generated\b|code generated\b)"
                            r"|\bDO NOT EDIT\b|(?<![\w@])@generated\b")
GENERATED_RULE = ("a line of the first ten starts, after comment markers, with a generator banner (Generated by, "
                  "This file was automatically generated, Autogenerated, Code generated), or holds DO NOT EDIT or @generated")


def is_generated(text):
    """(line, text) of the generated-file marker in the first ten lines, or None (GENERATED_RULE)."""
    for no, ln in enumerate((text or "").split("\n", 10)[:10], 1):
        if GENERATED_MARK.search(ln):
            return no, ln.strip()[:160]
    return None


class IndexView:
    """Read-only view of one commit of an index database, loaded into memory."""

    def __init__(self, path, head=None):
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        row = None
        if head:
            row = self.db.execute("SELECT * FROM commits WHERE hash=? ORDER BY id DESC LIMIT 1", (head,)).fetchone()
        if row is None:
            row = self.db.execute("SELECT * FROM commits ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            raise SystemExit(f"{path}: no indexed commit")
        self.commit = dict(row)
        cid = self.cid = row["id"]
        self.files = {}
        for r in self.db.execute("SELECT f.id, f.path, f.language, f.sha256, f.line_count, f.text, f.modified, "
                                 "m.name module FROM files f LEFT JOIN modules m ON m.id=f.module_id "
                                 "WHERE f.commit_id=? ORDER BY f.path", (cid,)):
            self.files[r["id"]] = dict(r)
        self.file_by_path = {f["path"]: f for f in self.files.values()}
        self.symbols = {}
        for r in self.db.execute("SELECT id, key, name, qualified_name, display_name, kind, parent_id, file_id, "
                                 "start_line, end_line, name_line, is_defined, signature, documentation "
                                 "FROM symbols WHERE commit_id=? ORDER BY id", (cid,)):
            self.symbols[r["id"]] = dict(r)
        self.rels = [dict(r) for r in self.db.execute(
            "SELECT kind, src_symbol_id src, dst_symbol_id dst, src_file_id sf, dst_file_id df, "
            "site_file_id site_file, site_line, site_col FROM relationships WHERE commit_id=? "
            "ORDER BY kind, src_symbol_id, dst_symbol_id, site_file_id, site_line, site_col, src_file_id, dst_file_id",
            (cid,))]
        for r in self.rels:  # file ends of symbol edges
            if r["src"] is not None:
                r["sf"] = self.symbols[r["src"]]["file_id"]
                r["df"] = self.symbols[r["dst"]]["file_id"]
        self.indexer = self.commit["indexer"]
        self._facts = [dict(r) for r in self.db.execute(
            "SELECT id, symbol_id, file_id, line, kind, value, source FROM facts "
            "WHERE commit_id=? ORDER BY kind, file_id, symbol_id, line, value, source", (cid,))]

    def facts(self, kind=None):
        if kind is None:
            return list(self._facts)
        return [r for r in self._facts if r["kind"] == kind]

    def path(self, file_id):
        f = self.files.get(file_id)
        return f["path"] if f else None

    def sym_path(self, sid):
        return self.path(self.symbols[sid]["file_id"])

    def module_of_path(self, path):
        f = self.file_by_path.get(path)
        return (f["module"] if f else None) or "(none)"

    def statements(self, sid):
        return [dict(r) for r in self.db.execute(
            "SELECT idx, start_line, end_line, kind, parent_idx, parts FROM statements "
            "WHERE commit_id=? AND symbol_id=? ORDER BY idx", (self.cid, sid))]

    def fingerprint(self):
        """A hash of what the index holds, without the time it was made."""
        h = hashlib.sha256()
        h.update(self.indexer.encode())
        for f in sorted(self.files.values(), key=lambda f: f["path"]):
            h.update(f"{f['path']}\0{f['sha256']}\0".encode())
        for s in sorted(self.symbols.values(), key=lambda s: (s["key"], s["file_id"], s["start_line"] or 0)):
            h.update(f"{s['key']}\0{self.path(s['file_id'])}\0{s['kind']}\0{s['start_line']}\0{s['end_line']}\0"
                     f"{s['is_defined']}\0{s['signature']}\n".encode())
        rows = sorted((r["kind"], self.symbols[r["src"]]["key"] if r["src"] is not None else "",
                       self.symbols[r["dst"]]["key"] if r["dst"] is not None else "", self.path(r["sf"]) or "",
                       self.path(r["df"]) or "", self.path(r["site_file"]) or "", r["site_line"] or 0) for r in self.rels)
        for r in rows:
            h.update(("\0".join(map(str, r)) + "\n").encode())
        frows = sorted((
            ft["kind"],
            self.symbols[ft["symbol_id"]]["key"] if ft["symbol_id"] in self.symbols else "",
            self.path(ft["file_id"]) or "",
            ft["line"] or 0,
            ft["value"] or "",
            ft["source"] or "",
        ) for ft in self._facts)
        for r in frows:
            h.update(("F\0" + "\0".join(map(str, r)) + "\n").encode())
        return h.hexdigest()


def is_function(sym):
    return sym["kind"] in FUNCTION_KINDS or sym["kind"].endswith("function") or sym["kind"].endswith("method")


def folder_of(path):
    return path.rsplit("/", 1)[0] if "/" in path else "(root)"


def tarjan(nodes, edges):
    """Strongly connected components with more than one node (or a self loop), each sorted, in a sorted list.
    edges: {node: iterable of nodes}. Iterative, deterministic."""
    index, low, on, stack, out = {}, {}, set(), [], []
    counter = [0]
    for root in sorted(nodes):
        if root in index:
            continue
        work = [(root, iter(sorted(edges.get(root, ()))))]
        index[root] = low[root] = counter[0]
        counter[0] += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter[0]
                    counter[0] += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(sorted(edges.get(w, ())))))
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[v])
                if low[v] == index[v]:
                    comp = []
                    while True:
                        w = stack.pop()
                        on.discard(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) > 1 or v in edges.get(v, ()):
                        out.append(sorted(comp))
    return sorted(out, key=lambda c: (-len(c), c))
