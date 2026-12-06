"""Exports embedded in the page, offered by its Export menu and written out by `lantern extract`.

Three kinds, each one zip with a manifest (commit if any, date, and every file with its size and hash):
  files     the source files at the described commit (--snapshot), or the working tree when asked
            for (--snapshot-worktree): manifest-files.json and files/<path>
  history   a git bundle of the described commit and its history (--snapshot-git):
            manifest-history.json and <project>.bundle; `git clone <project>.bundle` gives the commit
  database  a copy of the knowledge database the page was built from, with the absolute root of the
            indexed checkout taken out (--embed-db): manifest-database.json and the database file

--snapshot never falls back to the working tree: without the commit (a shallow clone, the wrong
--repo, no commit recorded) it stops. --snapshot-worktree takes the files git does not ignore
(git ls-files -co --exclude-standard), or every file when there is no git, lists the untracked ones
it takes, and always leaves out the page being written, the knowledge database and any other
Lantern database, the cache, and any page that carries Lantern exports itself. When the project is
a folder inside a larger git repository, both take only that folder, with paths relative to it.
Submodules are left out.

The exports share one size cap: the sizes are estimated first, and the zips are written entry by
entry and stop as soon as they pass the cap. Everything is deterministic: zip entries are sorted,
stamped with the commit date (or 1980-01-01) and packed by one thread, so the same inputs give a
byte-identical page. Nothing is written into the source repository: the bundle is made in a
temporary bare repository that fetches only the described commit from it.

`lantern extract` trusts nothing in the page: every entry must be named in its manifest and match
its hash, every target must be a place inside the output folder reached through real directories
only; all of this is checked for every export before the first file is written. On a disk that
ignores case, names that differ only in case are left out and listed. A symbolic link among the
source files that ends outside files/ (the rest: outside the folder), followed through the other
links as the filesystem would, or with an absolute target, is left out with a warning. A folder that is not empty is refused
unless asked (force). The file mode comes from the manifest, never from the zip.
"""
import base64
import hashlib
import html
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import zipfile

KINDS = ("files", "history", "database")
TAG = "application/x-lantern-export"
FLAGS = {"files": "--snapshot", "history": "--snapshot-git", "database": "--embed-db"}
SQLITE_HEAD = b"SQLite format 3\0"


class ExportError(Exception):
    pass


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _git(repo, *args, data=None):
    r = subprocess.run(["git", "-C", repo, "-c", "pack.threads=1", *args], input=data, capture_output=True)
    if r.returncode:
        raise ExportError(f"git {' '.join(args[:2])} failed in {repo}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def db_info(db_path):
    """The project name, its recorded root, the described commit and the build date of a knowledge database."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        meta = dict(db.execute("SELECT key, value FROM knowledge_meta").fetchall())
        cid = int(meta.get("commit_id") or 0)
        row = db.execute("SELECT p.name, p.root, c.hash FROM commits c JOIN projects p ON p.id=c.project_id "
                         "WHERE c.id=?", (cid,)).fetchone()
    finally:
        db.close()
    name, root, commit = row if row else ("project", "", "")
    return {"name": name, "root": root, "commit": commit or None, "built_at": meta.get("built_at")}


def _is_git(repo):
    if not repo or not os.path.isdir(repo):
        return False
    return subprocess.run(["git", "-C", repo, "rev-parse", "--git-dir"], capture_output=True).returncode == 0


def _has_commit(repo, commit):
    if not commit or not _is_git(repo):
        return False
    r = subprocess.run(["git", "-C", repo, "cat-file", "-e", commit + "^{commit}"], capture_output=True)
    return r.returncode == 0


def _need_commit(repo, commit, flag):
    if not repo or not os.path.isdir(repo):
        raise ExportError(f"{flag}: no repository at {repo or '(none recorded)'} (give --repo)")
    if not _is_git(repo):
        raise ExportError(f"{flag}: {repo} is not a git repository, so commit {commit or '(none recorded)'} "
                          f"cannot be read; --snapshot-worktree embeds the working tree instead")
    if not _has_commit(repo, commit):
        raise ExportError(f"{flag}: the repository at {repo} does not hold commit {commit or '(none recorded)'} "
                          f"(a shallow clone or the wrong --repo?); nothing is taken from the working tree "
                          f"unless --snapshot-worktree asks for it")


def _prefix(repo):
    """The folder of repo inside its git repository ("" at the top), with a trailing slash."""
    return _git(repo, "rev-parse", "--show-prefix").decode("utf-8", "surrogateescape").strip()


def _tree(repo, commit, prefix=""):
    """[(path, mode, blob id, size)] of the files of a commit under prefix (paths relative to it),
    sorted by path (submodules left out)."""
    out = []
    spec = commit + ":" + prefix.rstrip("/") if prefix else commit
    # --full-tree: without it, ls-tree run inside a folder lists only that folder of the tree it is given
    for e in _git(repo, "ls-tree", "-r", "-l", "-z", "--full-tree", spec).split(b"\0"):
        if not e:
            continue
        head, path = e.split(b"\t", 1)
        mode, typ, sha, size = head.split()
        if typ == b"blob":
            out.append((path.decode("utf-8", "surrogateescape"), int(mode, 8), sha.decode(), int(size)))
    return sorted(out)


def _blobs(repo, tree):
    """(path, mode, bytes) for each entry of _tree, read one blob at a time."""
    p = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for path, mode, sha, _ in tree:
            p.stdin.write(sha.encode() + b"\n")
            p.stdin.flush()
            head = p.stdout.readline().split()
            if len(head) < 3 or head[1] != b"blob":
                raise ExportError(f"git cat-file could not read {path} ({sha})")
            data = p.stdout.read(int(head[2]))
            p.stdout.read(1)
            yield path, mode, data
    finally:
        p.stdin.close()
        p.stdout.close()
        p.wait()


def _is_lantern_db(path):
    try:
        with open(path, "rb") as f:
            if f.read(16) != SQLITE_HEAD:
                return False
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return False
    return "knowledge_meta" in names or {"commits", "files", "symbols"} <= names


def _is_lantern_page(path):
    """A page that carries Lantern exports (embedding it would nest one export in another)."""
    if not path.lower().endswith((".html", ".htm")):
        return False
    try:
        with open(path, "rb") as f:
            return TAG.encode() in f.read()
    except OSError:
        return False


def _worktree(repo, skip):
    """([(path, mode, full path)], base, untracked) of the working tree under repo, paths relative to
    it: the files git does not ignore (untracked: those of them git does not track), or every file
    without git; never .git, the paths in skip (the page, the database, the cache), a Lantern
    database or a page with Lantern exports."""
    if not repo or not os.path.isdir(repo):
        raise ExportError(f"--snapshot-worktree: no directory at {repo or '(none recorded)'} (give --repo)")
    skip = [os.path.realpath(s) for s in skip if s]
    _internal_dirs = {".git", ".lantern", ".lantern-work", ".lantern-cache"}

    def skipped(full, rel=""):
        r = os.path.realpath(full)
        if any(r == s or r.startswith(s + os.sep) for s in skip):
            return True
        if rel:
            top = rel.split("/", 1)[0]
            if top in _internal_dirs:
                return True
        return False

    untracked = set()
    if _is_git(repo):
        # run inside repo, git lists only the files under it, relative to it
        def ls(*a):
            return {n.decode("utf-8", "surrogateescape") for n in _git(repo, "ls-files", *a, "-z").split(b"\0") if n}
        untracked = ls("-o", "--exclude-standard")
        rels, base = sorted(ls("-c") | untracked), repo
    else:
        rels, base = [], repo
        for d, dirs, files in os.walk(repo):
            linked = [x for x in dirs if os.path.islink(os.path.join(d, x))]  # a link to a folder is a link
            dirs[:] = sorted(x for x in dirs if x not in _internal_dirs and x not in linked and not skipped(os.path.join(d, x)))
            rels += [os.path.relpath(os.path.join(d, f), repo).replace(os.sep, "/") for f in files + linked]
        rels.sort()
    out = []
    for rel in rels:
        full = os.path.join(base, rel)
        if not os.path.lexists(full) or skipped(full, rel):
            continue
        if os.path.islink(full):
            out.append((rel, 0o120000, full))
        elif os.path.isfile(full) and not _is_lantern_db(full) and not _is_lantern_page(full):
            out.append((rel, 0o100755 if os.access(full, os.X_OK) else 0o100644, full))
    return out, base, sorted(untracked & {r for r, _, _ in out})


def _read_worktree(items):
    for rel, mode, full in items:
        if mode == 0o120000:
            yield rel, mode, os.readlink(full).encode("utf-8", "surrogateescape")
        else:
            with open(full, "rb") as f:
                yield rel, mode, f.read()


def _stamp(date):
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", date or "")
    t = tuple(int(x) for x in m.groups()) if m else (1980, 1, 1, 0, 0, 0)
    return t if t[0] >= 1980 else (1980, 1, 1, 0, 0, 0)


class _Budget:
    """The size cap the exports share; over() raises as soon as it is passed."""

    def __init__(self, max_mb):
        self.cap, self.used, self.parts = max_mb * 1e6, 0, []

    def check(self, kind, size, estimate=False):
        if self.used + size > self.cap:
            done = "".join(f"{k} {s / 1e6:.1f} MB, " for k, s in self.parts)
            what = "estimated at" if estimate else "at least"
            raise ExportError(f"the exports come to more than the {self.cap / 1e6:g} MB cap ({done}{kind} {what} "
                              f"{size / 1e6:.1f} MB); raise it with --snapshot-max-mb or leave an export out")

    def add(self, kind, size):
        self.check(kind, size)
        self.used += size
        self.parts.append((kind, size))


class _Zip:
    """A zip written entry by entry, the same bytes every time, stopped by the budget when too large."""

    def __init__(self, kind, date, budget):
        self.kind, self.date, self.budget = kind, date, budget
        self.buf = io.BytesIO()
        self.z = zipfile.ZipFile(self.buf, "w")

    def add(self, name, mode, data, deflate=True):
        zi = zipfile.ZipInfo(name, _stamp(self.date))
        zi.create_system = 3  # unix, so the mode below is read
        zi.external_attr = (mode & 0xFFFF) << 16
        zi.compress_type = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
        self.z.writestr(zi, data, compresslevel=9 if deflate else None)
        self.budget.check(self.kind, self.buf.tell())

    def close(self):
        self.z.close()
        data = self.buf.getvalue()
        self.budget.add(self.kind, len(data))
        return data


def _manifest(kind, info, date, source, files, extra=None):
    m = {"format": 1, "export": kind, "project": info["name"], "commit": None if source == "working tree" else info["commit"],
         "date": date or info["built_at"], "source": source, "files": files}
    m.update(extra or {})
    return (json.dumps(m, indent=1, ensure_ascii=False) + "\n").encode()


def _bundle(repo, commit, budget):
    """A bundle of the commit and its history, from a temporary repository that fetches only that commit."""
    try:
        r = subprocess.run(["git", "-C", repo, "rev-list", "--objects", "--disk-usage", commit],
                           capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            budget.check("history", int(r.stdout.strip()), estimate=True)
    except OSError:
        pass
    with tempfile.TemporaryDirectory(prefix="lantern-bundle-") as t:
        _git(t, "init", "-q", "--bare")
        # the commit may be on no branch, so upload-pack is told to hand out any object asked for
        _git(t, "fetch", "-q", "--no-tags", "--upload-pack",
             "git -c uploadpack.allowAnySHA1InWant=true upload-pack",
             _git(repo, "rev-parse", "--show-toplevel").decode().strip(), commit + ":refs/heads/snapshot")
        # git fetch can exit 0 and still not write the ref (a shallow source): check what it did
        got = subprocess.run(["git", "-C", t, "rev-parse", "--verify", "-q", "refs/heads/snapshot^{commit}"],
                             capture_output=True, text=True)
        if got.returncode or got.stdout.strip() != _git(repo, "rev-parse", commit + "^{commit}").decode().strip():
            raise ExportError(f"--snapshot-git: fetching commit {commit[:12]} from {repo} did not give it "
                              f"(a shallow clone? run 'git fetch --unshallow' there)")
        _git(t, "symbolic-ref", "HEAD", "refs/heads/snapshot")
        out = os.path.join(t, "x.bundle")
        _git(t, "bundle", "create", "-q", out, "HEAD", "refs/heads/snapshot")
        if not os.path.exists(out):
            raise ExportError("--snapshot-git: git bundle create wrote no bundle")
        _git(t, "bundle", "verify", "-q", out)
        heads = _git(t, "bundle", "list-heads", out).decode()
        if commit not in heads and _git(t, "rev-parse", "HEAD").decode().strip() not in heads:
            raise ExportError("--snapshot-git: the bundle does not hold the described commit")
        with open(out, "rb") as f:
            return f.read()


def make_exports(db_path, kinds, repo=None, max_mb=50, worktree=False, skip=(), log=print):
    """The exports asked for, as [{kind, name, data}], or ExportError when one cannot be made or
    together they pass max_mb. worktree: the files export comes from the working tree; skip: paths
    it always leaves out (the page being written, the cache)."""
    kinds = [k for k in KINDS if k in set(kinds)]
    if not kinds:
        return []
    info = db_info(db_path)
    repo = repo or info["root"]
    tag = info["name"] + ("-" + info["commit"][:12] if info["commit"] else "")
    budget = _Budget(max_mb)
    out = []
    date = tree = None
    if "history" in kinds or ("files" in kinds and not worktree):
        _need_commit(repo, info["commit"], "--snapshot-git" if "history" in kinds and ("files" not in kinds or worktree) else "--snapshot")
        prefix = _prefix(repo)
        tree = _tree(repo, info["commit"], prefix)
        date = _git(repo, "show", "-s", "--format=%cI", info["commit"]).decode().strip()
        if prefix and "history" in kinds:
            log(f"warning: --snapshot-git bundles the whole repository that holds {prefix}, not only the project")
        if "history" in kinds and _git(repo, "rev-parse", "--is-shallow-repository").decode().strip() != "false":
            raise ExportError(f"--snapshot-git: {repo} is a shallow clone, so its history cannot be bundled; "
                              f"run 'git fetch --unshallow' there first, or leave out --snapshot-git")
    if "database" in kinds:
        budget.check("database", os.path.getsize(db_path), estimate=True)
    if "files" in kinds:
        if worktree:
            items, base, untracked = _worktree(repo, [db_path, *skip])
            if untracked:
                log(f"warning: --snapshot-worktree embeds {len(untracked)} untracked files git does not ignore: "
                    + ", ".join(untracked[:20]) + (", ..." if len(untracked) > 20 else ""))
            budget.check("files", sum(os.lstat(full).st_size for _, _, full in items) / 20, estimate=True)
            stream, fdate, source = _read_worktree(items), None, "working tree"
        else:
            # text compresses about four to ten times: a tree more than 20 times the cap cannot fit
            budget.check("files", sum(s for _, _, _, s in tree) / 20, estimate=True)
            stream, fdate, source = _blobs(repo, tree), date, "git"
        z, files = _Zip("files", fdate, budget), []
        for p, m, b in stream:
            z.add("files/" + p, m, b)
            files.append({"path": p, "mode": f"{m:o}", "sha256": _sha(b), "size": len(b)})
        z.add("manifest-files.json", 0o100644, _manifest("files", info, fdate, source, files))
        out.append({"kind": "files", "name": tag + "-files.zip", "data": z.close()})
    if "history" in kinds:
        b = _bundle(repo, info["commit"], budget)
        bn = info["name"] + ".bundle"
        files = [{"path": p, "git": s, "size": n} for p, _, s, n in tree]  # git's own blob ids: no blob is read
        man = _manifest("history", info, date, "git", files, {"bundle": {"path": bn, "sha256": _sha(b), "size": len(b)}})
        z = _Zip("history", date, budget)
        z.add("manifest-history.json", 0o100644, man)
        z.add(bn, 0o100644, b, deflate=False)
        out.append({"kind": "history", "name": tag + "-history.zip", "data": z.close()})
    if "database" in kinds:
        b = _db_without_root(db_path, info["root"], log)
        dn = os.path.basename(db_path)
        man = _manifest("database", info, None, "database", [{"path": dn, "sha256": _sha(b), "size": len(b)}])
        z = _Zip("database", info["built_at"], budget)
        z.add("manifest-database.json", 0o100644, man)
        z.add(dn, 0o100644, b)
        out.append({"kind": "database", "name": tag + "-database.zip", "data": z.close()})
    for x in out:
        log(f"export {x['kind']}: {x['name']}, {len(x['data']) / 1e6:.2f} MB")
    return out


def root_pattern(root):
    """How the absolute root of the checkout is found in a text, shared by the page and the database
    export: as written and resolved, escaped for HTML, and with Graphviz's &#45; for a dash; only where
    a path starts (not inside a URL or a longer path), and either followed by "/" (a prefix) or ending
    the path (the root itself). Returns (forms, regex) for strip_root."""
    roots = {r.rstrip("/") for r in (root, os.path.realpath(root) if root else "") if r and r.rstrip("/")}
    forms = sorted({f for r in roots for e in (r, html.escape(r)) for f in (e, e.replace("-", "&#45;"))},
                   key=len, reverse=True)
    if not forms:
        return [], None
    return forms, re.compile(r"(?<![\w.~/:-])(?:" + "|".join(map(re.escape, forms)) + r")(/|(?![\w-]|\.\w))")


def strip_root(s, pattern):
    """s with "<root>/" taken out and the bare root replaced by "." (pattern from root_pattern)."""
    forms, rx = pattern
    if not rx or not isinstance(s, str) or not any(f in s for f in forms):
        return s
    return rx.sub(lambda m: "" if m.group(1) == "/" else ".", s)


# columns that hold code as indexed, like the file texts (statements and their parts, and diff patches)
CODE_COLUMNS = {("statements", "parts"), ("commit_diffs", "payload")}


def _is_abs(s):
    """One absolute path of the build machine (spaces allowed) or a file:// URL."""
    return isinstance(s, str) and "\n" not in s and (s.startswith("file://") or os.path.isabs(s))


# an absolute path inside a text: "/" then two or more path parts, where a path starts
_ABS_IN = re.compile(r"(?:file://|(?<=-[IL])|(?<=-isystem)|(?<=-iquote)|(?<![^\W_])(?<![.~/:<-]))/[\w.+](?:[\w.+ -]*[\w.+-])?(?:/[\w.+-]+)+/?")
# a command-line flag written against a path (-I/x, -F/x, -isystem/x, --sysroot=/x): blanked before the search
_FLAG = re.compile(r"(?:(?<=\s)|^|(?<=[\"'(,]))-{1,2}[A-Za-z][\w-]*=?(?=/)")
# a glob: * or [ right after a /, or * or ? that continue the last part (a path character follows,
# after at most one dot). When unsure it is a path: a false warning is harmless, a missed path is not.
_GLOB_AFTER = re.compile(r"(?<=/)[*\[]|\*+(?=\.?(?:[\w/\[]|\?[\w*/\[]))|\?(?=[\w*/\[])")


def _abs_in(s):
    """The first absolute path in s, or None. A glob is no path: * or [ right after a / (**/testing/**,
    /usr/local/*.h, /a/b/[ch]), or * or ? continuing the last part (/a/test*.cc, /a/b?c). A path in
    *emphasis*, **bold** or _emphasis_ (also before a sentence's final .), in <code>, quotes or brackets,
    followed by [..] (/a/b[i]), after a flag such as -I, -F, -isystem or --sysroot=, or whose first part holds a space
    (/My Drive/p) is a path; later parts hold no spaces, so /Users/John Smith/x is found as /Users/John."""
    if not isinstance(s, str):
        return None
    t = _FLAG.sub(lambda m: " " * len(m.group(0)), s)  # a compiler flag glued to a path: -F/x, -isysroot/x
    for m in _ABS_IN.finditer(t):
        if not _GLOB_AFTER.match(t, m.end()):
            return m.group(0)
    return None


def _no_abs(v):
    """A value that is one absolute path (or file:// URL) of the build machine becomes its file name;
    a JSON object or list has each such string inside it changed the same way."""
    def one(s):
        if not _is_abs(s):
            return s
        p = s[len("file://"):] if s.startswith("file://") else s
        return os.path.basename(p.rstrip("/"))

    def walk(x):
        if isinstance(x, dict):
            return {k: walk(y) for k, y in x.items()}
        if isinstance(x, list):
            return [walk(y) for y in x]
        return one(x)
    if not isinstance(v, str):
        return v
    if v[:1] in "{[":
        try:
            return json.dumps(walk(json.loads(v)), indent=1, sort_keys=True)
        except ValueError:
            return v
    return one(v)


def _db_without_root(db_path, root, log=print):
    """The bytes of a copy of the knowledge database with the build machine's folders taken out:
    the root of the checkout leaves every text (root_pattern: "<root>/" goes, the bare root becomes
    "."), projects.root is emptied, and the paths in knowledge_meta and projects.config (the index,
    the knowledge folder, the config file) become file names. File texts (columns named text) stay
    exactly as indexed, as on the page. The statistics tables are computed again and the copy is
    vacuumed, so no old row or page still holds the root. Any text that still does is named in the
    log, every table included."""
    pattern = root_pattern(root)
    forms = pattern[0]
    with tempfile.TemporaryDirectory(prefix="lantern-db-") as t:
        p = os.path.join(t, "copy.sqlite")
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        db = sqlite3.connect(p)
        try:
            src.backup(db)
            src.close()
            db.create_function("lantern_strip", 1, lambda s: strip_root(s, pattern), deterministic=True)
            db.create_function("lantern_no_abs", 1, _no_abs, deterministic=True)

            def q(n):
                return '"' + n.replace('"', '""') + '"'

            def tables(internal=False):
                return db.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"
                                  + ("" if internal else " AND name NOT LIKE 'sqlite_%'")).fetchall()

            def text_cols(name):
                return [r[1] for r in db.execute(f"PRAGMA table_xinfo({q(name)})") if r[1] != "text"]

            def has(c):
                return "(" + " OR ".join([f"instr({c}, ?) > 0"] * len(forms)) + ")"
            names = tables()
            virtual = {n for n, sql in names if (sql or "").upper().startswith("CREATE VIRTUAL")}
            shadow = {n for n, _ in names for v in virtual if n.startswith(v + "_")}
            if forms:
                for name, _ in names:
                    if name in shadow:
                        continue
                    for col in text_cols(name):
                        c = q(col)
                        sql = (f"UPDATE {q(name)} SET {c} = lantern_strip({c}) "
                               f"WHERE typeof({c}) = 'text' AND {has(c)}")
                        try:
                            db.execute(sql, forms)
                        except sqlite3.IntegrityError:
                            db.execute(sql.replace("UPDATE", "UPDATE OR IGNORE", 1), forms)
            present = {n for n, _ in names}
            if "projects" in present:
                db.execute("UPDATE projects SET root = '', config = lantern_no_abs(config)")
            if "knowledge_meta" in present:
                db.execute("UPDATE knowledge_meta SET value = lantern_no_abs(value)")
            for v in virtual:  # a full-text index keeps the old words until it is merged
                try:
                    db.execute(f"INSERT INTO {q(v)}({q(v)}) VALUES ('optimize')")
                except sqlite3.DatabaseError:
                    log(f"warning: --embed-db: the search index {v} could not be merged; old words may remain")
            if "sqlite_stat1" in {n for n, _ in tables(True)}:
                db.execute("ANALYZE")  # the statistics sample rows: computed again from the clean ones
            db.commit()
            left = []
            if forms:
                for name, _ in tables(True):
                    for col in text_cols(name):
                        c = q(col)
                        n = db.execute(f"SELECT count(*) FROM {q(name)} WHERE typeof({c}) = 'text' "
                                       f"AND lantern_strip({c}) != {c}").fetchone()[0]
                        if n:
                            left.append(f"{name}.{col} ({n})")
            if left:
                log("warning: --embed-db: the root of the checkout is still in " + ", ".join(left))
            # any other absolute path outside the file texts (a folder of the build machine, a system
            # header in a name): named, with one example, so the builder can judge it
            db.create_function("lantern_abs", 1, _abs_in,
                               deterministic=True)
            seen = []
            for name, sql in tables(True):
                if name in shadow:
                    continue  # a full-text index's own tables: checked through the index itself
                cols = text_cols(name)
                # a file's own text in the index (target file:<path>) is a file text
                code = " AND target NOT LIKE 'file:%'" if name in virtual and "target" in cols else ""
                for col in cols:
                    if (name, col) in CODE_COLUMNS:
                        continue
                    c = q(col)
                    n, ex = db.execute(f"SELECT count(*), min(lantern_abs({c})) FROM {q(name)} "
                                       f"WHERE typeof({c}) = 'text' AND lantern_abs({c}) IS NOT NULL{code}").fetchone()
                    if n:
                        seen.append(f"{name}.{col} ({n}, e.g. {ex.strip()})")
            if seen:
                log("warning: --embed-db: absolute paths outside file texts remain in " + "; ".join(seen))
            db.execute("VACUUM")
        finally:
            db.close()
        with open(p, "rb") as f:
            return f.read()


def export_tags(exports):
    """The script elements that carry the exports in the page: inline base64 (single-file builds)
    or a sidecar data-href relative link (chunked --dir builds); every attribute is escaped."""
    def a(v):
        return html.escape(str(v), quote=True)

    parts = []
    for x in exports:
        size = x["size"] if "size" in x else len(x.get("data") or b"")
        if x.get("href"):
            parts.append(
                f'<script type="{TAG}" data-kind="{a(x["kind"])}" data-name="{a(x["name"])}" '
                f'data-size="{size}" data-href="{a(x["href"])}"></script>\n'
            )
        else:
            parts.append(
                f'<script type="{TAG}" data-kind="{a(x["kind"])}" data-name="{a(x["name"])}" '
                f'data-size="{size}">' + base64.b64encode(x["data"]).decode("ascii") + "</script>\n"
            )
    return "".join(parts)


def read_exports(page_path):
    try:
        with open(page_path, encoding="utf-8") as f:
            page = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise ExportError(f"cannot read {page_path}: {getattr(e, 'strerror', None) or e}")
    pat = re.compile(
        r'<script type="' + re.escape(TAG)
        + r'" data-kind="([^"<>]*)" data-name="([^"<>]*)" data-size="(\d+)"(?: data-href="([^"<>]*)")?>([A-Za-z0-9+/=]*)</script>'
    )
    out = []
    base_dir = os.path.dirname(os.path.abspath(page_path))
    for m in pat.finditer(page):
        href = html.unescape(m.group(4)) if m.group(4) else ""
        if href:
            parts = _split(href)
            full = os.path.join(base_dir, *parts)
            try:
                with open(full, "rb") as ef:
                    data = ef.read()
            except OSError as e:
                raise ExportError(f"{page_path}: missing sidecar export {href}: {e}")
        else:
            try:
                data = base64.b64decode(m.group(5), validate=True)
            except ValueError:
                raise ExportError(f"{page_path}: an export is not valid base64")
        out.append({"kind": html.unescape(m.group(1)), "name": html.unescape(m.group(2)), "data": data})
    return out


def _split(name):
    if not name or name.startswith("/") or "\\" in name or "\0" in name:
        raise ExportError(f"unsafe path in export: {name!r}")
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ExportError(f"unsafe path in export: {name!r}")
    return parts


def _check_target(root, name):
    """Raise unless name can be written under root: every existing directory on the way is a real
    directory (no symbolic link, nothing else in the way) and the entry itself is not a directory.
    Nothing is created."""
    parts = _split(name)
    cur = root
    for p in parts[:-1]:
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            raise ExportError(f"{name}: {cur} is a symbolic link; nothing is written through one")
        if os.path.lexists(cur) and not os.path.isdir(cur):
            raise ExportError(f"{name}: {cur} is in the way (not a directory)")
    p = os.path.join(cur, parts[-1])
    if os.path.isdir(p) and not os.path.islink(p):
        raise ExportError(f"{name}: {p} is a directory")


def _link_text(name, data):
    t = data.decode("utf-8", "surrogateescape")
    if not t or "\0" in t:
        raise ExportError(f"{name}: a symbolic link with an empty or unsafe target")
    return t


def _resolve(root, path, links, planned):
    """Where path (relative to root) ends once every symbolic link on the way is followed as the
    filesystem would: the planned links first, then links already in the folder for parts the
    extract does not replace. Returns the parts under root, or None when it leaves root (or loops)."""
    done, todo, hops = [], path.split("/"), 0
    while todo:
        p = todo.pop(0)
        if p in ("", "."):
            continue
        if p == "..":
            if not done:
                return None
            done.pop()
            continue
        done.append(p)
        key = "/".join(done)
        t = links.get(key)
        if t is None and key not in planned:
            full = os.path.join(root, *done)
            if os.path.islink(full):
                t = os.readlink(full)
        if t is None:
            continue
        hops += 1
        if hops > 40:
            return None
        done.pop()
        if t.startswith("/"):
            t = os.path.normpath(t)
            if not (t == root or t.startswith(root + os.sep)):
                return None
            done, t = [], os.path.relpath(t, root)
        todo = t.split("/") + todo
    return done


def _ignores_case(outdir):
    """True when the disk that holds outdir (or its nearest existing parent) treats names that differ
    only in case as one: a probe file is made there and looked up in upper case."""
    d = os.path.abspath(outdir)
    while not os.path.isdir(d):
        d = os.path.dirname(d)
    fd, p = tempfile.mkstemp(prefix=".lantern-case-probe-", dir=d)
    os.close(fd)
    try:
        q = os.path.join(d, os.path.basename(p).upper())
        return os.path.exists(q)
    finally:
        os.remove(p)


def _outside_links(root, entries, planned):
    """The planned links that end outside root, followed through each other and through the links
    already in the folder. A link left out can change where another one ends, so this repeats until
    nothing more leaves."""
    links = {n: _link_text(n, d) for n, m, d in entries if m == 0o120000}
    out = sorted(n for n, t in links.items() if t.startswith("/"))  # an absolute target is never inside
    for n in out:
        del links[n]

    def leaves(n, t):
        # a link in the extracted tree (files/...) must stay in that tree, not only in the output folder
        end = _resolve(root, "/".join(n.split("/")[:-1] + [t]), links, planned)
        top = n.split("/")[0]
        return end is None or (top == "files" and "/" in n and end[:1] != ["files"])
    while True:
        bad = sorted(n for n, t in links.items() if leaves(n, t))
        if not bad:
            return out
        out += bad
        for n in bad:
            del links[n]


def _target(root, name):
    """Where an entry goes: the directories on the way are made when missing, and each one checked
    again to be a real directory inside root."""
    parts = _split(name)
    cur = root
    for p in parts[:-1]:
        cur = os.path.join(cur, p)
        if os.path.islink(cur) or (os.path.lexists(cur) and not os.path.isdir(cur)):
            raise ExportError(f"{name}: {cur} is a symbolic link or not a directory")
        if not os.path.lexists(cur):
            os.mkdir(cur)
    if os.path.realpath(cur) != cur or not (cur == root or cur.startswith(root + os.sep)):
        raise ExportError(f"{name}: leads outside the folder")
    return os.path.join(cur, parts[-1])


def _write(p, data, mode):
    if os.path.lexists(p):
        os.remove(p)  # a file or a link; a link is removed, never followed
    if mode & 0o170000 == 0o120000:
        os.symlink(data.decode("utf-8", "surrogateescape"), p)
        return
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o755 if mode & 0o111 else 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _mode(f):
    """The mode a manifest gives a file: a regular file unless it says link (120000) or executable."""
    try:
        m = int(str(f.get("mode") or "100644"), 8)
    except ValueError:
        raise ExportError(f"{f.get('path')}: bad mode in the manifest")
    if m == 0o120000 or m & 0o170000 == 0o120000:
        return 0o120000
    return 0o100755 if m & 0o111 else 0o100644


def _plan(x):
    """[(entry name, mode, bytes)] of one export, manifest first, each checked against the manifest."""
    try:
        z = zipfile.ZipFile(io.BytesIO(x["data"]))
    except zipfile.BadZipFile:
        raise ExportError(f"the {x['kind']} export is not a zip")
    with z:
        names = z.namelist()
        if len(set(names)) != len(names):
            raise ExportError(f"the {x['kind']} export names an entry twice")
        mans = [n for n in names if re.fullmatch(r"manifest-\w+\.json", n)]
        if len(mans) != 1:
            raise ExportError(f"the {x['kind']} export has {'no' if not mans else 'more than one'} manifest")
        try:
            raw = z.read(mans[0])
            man = json.loads(raw)
            pre = "files/" if x["kind"] == "files" else ""
            want = {pre + f["path"]: (f.get("sha256"), _mode(f)) for f in man["files"]}
            if "bundle" in man:
                want = {man["bundle"]["path"]: (man["bundle"]["sha256"], 0o100644)}
        except (ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile):
            raise ExportError(f"the manifest of the {x['kind']} export cannot be read")
        todo = [(mans[0], 0o100644, raw)]
        for n in names:
            if n == mans[0]:
                continue
            if n not in want or not want[n][0]:
                raise ExportError(f"{n}: not in the manifest of the {x['kind']} export")
            data = z.read(n)
            if _sha(data) != want[n][0]:
                raise ExportError(f"{n}: SHA-256 differs from the manifest")
            todo.append((n, want[n][1], data))
        missing = sorted(set(want) - set(names))
        if missing:
            raise ExportError(f"{missing[0]}: in the manifest but not in the {x['kind']} export")
    return man, todo


def extract(page_path, outdir, log=print, force=False):
    """Write every export in the page to outdir (files under outdir/files, the bundle, the database
    and each manifest beside them). Every entry of every export is checked first (named in its
    manifest, matching its SHA-256, a safe place to write, no two names that differ only in case);
    only then is anything written. A folder that is not empty is refused unless force, and then a
    file of the same name is replaced. A symbolic link that ends outside outdir, followed through
    the other links, is not written; the log lists those. Returns the exports."""
    exports = read_exports(page_path)
    if not exports:
        raise ExportError(f"{page_path} carries no exports (build it with --snapshot, --snapshot-worktree, "
                          f"--snapshot-git or --embed-db)")
    if os.path.lexists(outdir) and (os.path.islink(outdir) or not os.path.isdir(outdir)):
        raise ExportError(f"{outdir} is not a directory")
    if os.path.isdir(outdir) and os.listdir(outdir) and not force:
        raise ExportError(f"{outdir} is not empty; use --force to write into it (files of the same name are replaced)")
    root = os.path.realpath(outdir)
    plans = [(x, *_plan(x)) for x in exports]
    entries = [(n, mode, data) for _, _, todo in plans for n, mode, data in todo]
    if len({n for n, _, _ in entries}) != len(entries):
        raise ExportError("two exports name the same entry")
    # on a disk that ignores case, two names (or folders) that differ only in case are one place:
    # every entry under such a name is left out and listed; elsewhere they are all written
    clash = set()
    if _ignores_case(outdir):
        seen = {}
        for n, _, _ in entries:
            parts = _split(n)
            for i in range(1, len(parts) + 1):
                p = "/".join(parts[:i])
                seen.setdefault(p.casefold(), set()).add(p)
        clash = {p for names in seen.values() if len(names) > 1 for p in names}
    if clash:
        def under(n):
            parts = n.split("/")
            return any("/".join(parts[:i]) in clash for i in range(1, len(parts) + 1))
        gone = sorted(n for n, _, _ in entries if under(n))
        log(f"warning: {outdir} is on a disk that ignores case, so {len(gone)} entries whose names differ only "
            f"in case are not written: " + ", ".join(gone[:20]) + (", ..." if len(gone) > 20 else ""))
        entries = [e for e in entries if e[0] not in set(gone)]
        plans = [(x, man, [e for e in todo if e[0] == todo[0][0] or e[0] not in set(gone)]) for x, man, todo in plans]
    planned, folders = set(), set()
    for n, _, _ in entries:
        parts = _split(n)
        for i in range(1, len(parts) + 1):
            planned.add("/".join(parts[:i]))
            if i < len(parts):
                folders.add("/".join(parts[:i]))
    links = {n for n, mode, _ in entries if mode == 0o120000}
    for n, mode, data in entries:
        _check_target(root, n)
        parts = n.split("/")
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in links:
                raise ExportError(f"{n}: its folder {'/'.join(parts[:i])} is a symbolic link; nothing is written through one")
    for n, _, _ in entries:
        if n in folders:
            raise ExportError(f"{n}: both a file and a folder in the exports")
    skipped = set(_outside_links(root, entries, planned))
    if skipped:
        log(f"warning: {len(skipped)} symbolic links end outside the folder they belong to (files/ for the "
            f"source files, {outdir} for the rest) and are not written: "
            + ", ".join(sorted(skipped)[:20]) + (", ..." if len(skipped) > 20 else ""))
    os.makedirs(root, exist_ok=True)
    for x, man, todo in plans:
        n_written = 0
        for n, mode, data in todo:
            if n in skipped:
                continue
            _write(_target(root, n), data, mode)
            n_written += 1
        log(f"{x['kind']}: {n_written - 1} files to {outdir} (commit {(man.get('commit') or 'none')[:12]}, {man.get('date')})")
    return exports
