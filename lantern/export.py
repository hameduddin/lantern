"""Exports embedded in the page, offered by its Export menu and written out by `lantern extract`.

Three kinds, each one zip with a manifest (commit if any, date, and every file with its SHA-256):
  files     the source files at the described commit (git), or the working tree when there is no git
            (--snapshot): manifest-files.json and files/<path>
  history   a git bundle of the described commit and its history (--snapshot-git):
            manifest-history.json and <project>.bundle; `git clone <project>.bundle` gives the commit
  database  the knowledge database the page was built from, byte for byte (--embed-db):
            manifest-database.json and the database file

Everything is deterministic: zip entries are sorted, stamped with the commit date (or 1980-01-01)
and packed by one thread, so the same inputs give a byte-identical page. Nothing is written into
the source repository: the bundle is made in a temporary bare repository that fetches from it.
"""
import base64
import hashlib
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


def _has_commit(repo, commit):
    if not commit or not os.path.isdir(repo):
        return False
    r = subprocess.run(["git", "-C", repo, "cat-file", "-e", commit + "^{commit}"], capture_output=True)
    return r.returncode == 0


def source_files(repo, commit):
    """[(path, mode, bytes)] sorted by path, the commit date and where they came from: the tree of
    the commit when the repository has it, else the working tree (without .git)."""
    if _has_commit(repo, commit):
        out = []
        ents = _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0")
        blobs = []
        for e in ents:
            if not e:
                continue
            head, path = e.split(b"\t", 1)
            mode, typ, sha = head.split(b" ")
            if typ == b"blob":  # submodules (commit entries) are not part of this tree's files
                blobs.append((path.decode("utf-8", "surrogateescape"), int(mode, 8), sha.decode()))
        raw = _git(repo, "cat-file", "--batch", data="".join(s + "\n" for _, _, s in blobs).encode())
        pos = 0
        for path, mode, sha in blobs:
            nl = raw.index(b"\n", pos)
            size = int(raw[pos:nl].split(b" ")[2])
            out.append((path, mode, raw[nl + 1:nl + 1 + size]))
            pos = nl + 1 + size + 1
        date = _git(repo, "show", "-s", "--format=%cI", commit).decode().strip()
        return sorted(out), date, "git"
    if not os.path.isdir(repo):
        raise ExportError(f"no repository at {repo} to take the files from (give --repo)")
    out = []
    for d, dirs, files in os.walk(repo):
        dirs[:] = sorted(x for x in dirs if x != ".git")
        for fn in files:
            p = os.path.join(d, fn)
            rel = os.path.relpath(p, repo).replace(os.sep, "/")
            if os.path.islink(p):
                out.append((rel, 0o120000, os.readlink(p).encode()))
            elif os.path.isfile(p):
                with open(p, "rb") as f:
                    out.append((rel, 0o100755 if os.access(p, os.X_OK) else 0o100644, f.read()))
    return sorted(out), None, "working tree"


def _stamp(date):
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", date or "")
    t = tuple(int(x) for x in m.groups()) if m else (1980, 1, 1, 0, 0, 0)
    return t if t[0] >= 1980 else (1980, 1, 1, 0, 0, 0)


def _zip(entries, date):
    """A zip of [(name, mode, bytes, deflate)] in the given order, the same bytes every time."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, mode, data, deflate in entries:
            zi = zipfile.ZipInfo(name, _stamp(date))
            zi.create_system = 3  # unix, so the mode below is read
            zi.external_attr = (mode & 0xFFFF) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
            z.writestr(zi, data, compresslevel=9 if deflate else None)
    return buf.getvalue()


def _manifest(kind, info, date, source, files, extra=None):
    m = {"format": 1, "export": kind, "project": info["name"], "commit": None if source == "working tree" else info["commit"],
         "date": date or info["built_at"], "source": source,
         "files": [{"path": p, "sha256": _sha(b), "size": len(b)} for p, _, b in files]}
    m.update(extra or {})
    return (json.dumps(m, indent=1, ensure_ascii=False) + "\n").encode()


def _bundle(repo, commit):
    if not _has_commit(repo, commit):
        raise ExportError(f"--snapshot-git needs a git repository holding commit {commit or '(none recorded)'}; "
                          f"{repo or '(no repository)'} does not (give --repo)")
    with tempfile.TemporaryDirectory(prefix="lantern-bundle-") as t:
        _git(t, "init", "-q", "--bare")
        _git(t, "fetch", "-q", "--no-tags", os.path.abspath(repo), "+refs/*:refs/src/*", "+HEAD:refs/src/HEAD")
        if subprocess.run(["git", "-C", t, "cat-file", "-e", commit + "^{commit}"], capture_output=True).returncode:
            raise ExportError(f"commit {commit[:12]} is in {repo} but on no branch or tag, so it cannot be bundled")
        _git(t, "update-ref", "refs/heads/snapshot", commit)
        _git(t, "symbolic-ref", "HEAD", "refs/heads/snapshot")
        for ref in _git(t, "for-each-ref", "--format=%(refname)", "refs/src").decode().split():
            _git(t, "update-ref", "-d", ref)
        out = os.path.join(t, "x.bundle")
        _git(t, "bundle", "create", "-q", out, "HEAD", "refs/heads/snapshot")
        with open(out, "rb") as f:
            return f.read()


def make_exports(db_path, kinds, repo=None, max_mb=50, log=print):
    """The exports asked for, as [{kind, name, data}], or ExportError when one cannot be made or
    together they pass max_mb."""
    kinds = [k for k in KINDS if k in set(kinds)]
    if not kinds:
        return []
    info = db_info(db_path)
    repo = repo or info["root"]
    tag = info["name"] + ("-" + info["commit"][:12] if info["commit"] else "")
    out = []
    files = date = source = None
    if "files" in kinds or "history" in kinds:
        files, date, source = source_files(repo, info["commit"]) if ("files" in kinds or _has_commit(repo, info["commit"])) else (None, None, None)
    if "files" in kinds:
        entries = [("manifest-files.json", 0o100644, _manifest("files", info, date, source, files), True)]
        entries += [("files/" + p, m, b, True) for p, m, b in files]
        out.append({"kind": "files", "name": tag + "-files.zip", "data": _zip(entries, date)})
    if "history" in kinds:
        b = _bundle(repo, info["commit"])
        bn = info["name"] + ".bundle"
        man = _manifest("history", info, date, source, files, {"bundle": {"path": bn, "sha256": _sha(b), "size": len(b)}})
        out.append({"kind": "history", "name": tag + "-history.zip",
                    "data": _zip([("manifest-history.json", 0o100644, man, True), (bn, 0o100644, b, False)], date)})
    if "database" in kinds:
        with open(db_path, "rb") as f:
            b = f.read()
        dn = os.path.basename(db_path)
        man = _manifest("database", info, None, "database", [(dn, 0, b)])
        out.append({"kind": "database", "name": tag + "-database.zip",
                    "data": _zip([("manifest-database.json", 0o100644, man, True), (dn, 0o100644, b, True)], info["built_at"])})
    total = sum(len(x["data"]) for x in out)
    if total > max_mb * 1e6:
        sizes = ", ".join(f"{x['kind']} {len(x['data']) / 1e6:.1f} MB" for x in out)
        raise ExportError(f"the exports come to {total / 1e6:.1f} MB ({sizes}), over the {max_mb:g} MB cap; "
                          f"raise it with --snapshot-max-mb or leave an export out")
    for x in out:
        log(f"export {x['kind']}: {x['name']}, {len(x['data']) / 1e6:.2f} MB")
    return out


def export_tags(exports):
    """The script elements that carry the exports in the page (base64, no line breaks)."""
    return "".join(f'<script type="{TAG}" data-kind="{x["kind"]}" data-name="{x["name"]}" data-size="{len(x["data"])}">'
                   + base64.b64encode(x["data"]).decode("ascii") + "</script>\n" for x in exports)


def read_exports(page_path):
    with open(page_path, encoding="utf-8") as f:
        page = f.read()
    pat = re.compile(r'<script type="' + re.escape(TAG) + r'" data-kind="(\w+)" data-name="([^"]+)" data-size="(\d+)">([A-Za-z0-9+/=]*)</script>')
    return [{"kind": m.group(1), "name": m.group(2), "data": base64.b64decode(m.group(4))} for m in pat.finditer(page)]


def _safe_path(outdir, name):
    p = os.path.normpath(os.path.join(outdir, name))
    if os.path.isabs(name) or name.startswith("..") or not p.startswith(os.path.normpath(outdir) + os.sep):
        raise ExportError(f"unsafe path in export: {name}")
    return p


def extract(page_path, outdir, log=print):
    """Write every export in the page to outdir (files under outdir/files, the bundle, the database
    and each manifest beside them) and check each file against its manifest. Returns the exports."""
    exports = read_exports(page_path)
    if not exports:
        raise ExportError(f"{page_path} carries no exports (build it with --snapshot, --snapshot-git or --embed-db)")
    os.makedirs(outdir, exist_ok=True)
    for x in exports:
        with zipfile.ZipFile(io.BytesIO(x["data"])) as z:
            names = z.namelist()
            man = json.loads(z.read(next(n for n in names if n.startswith("manifest-"))))
            want = {f["path"]: f["sha256"] for f in man["files"]}
            if "bundle" in man:
                want = {man["bundle"]["path"]: man["bundle"]["sha256"]}
            for n in names:
                zi = z.getinfo(n)
                data = z.read(n)
                p = _safe_path(outdir, n)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                mode = zi.external_attr >> 16
                if os.path.lexists(p):
                    os.remove(p)
                if mode & 0o170000 == 0o120000:
                    os.symlink(data.decode(), p)
                else:
                    with open(p, "wb") as f:
                        f.write(data)
                    if mode & 0o111:
                        os.chmod(p, 0o755)
                rel = n[len("files/"):] if x["kind"] == "files" else n
                if not n.startswith("manifest-") and rel in want and _sha(data) != want[rel]:
                    raise ExportError(f"{n}: SHA-256 differs from the manifest")
            log(f"{x['kind']}: {len(names) - 1} files to {outdir} (commit {(man.get('commit') or 'none')[:12]}, {man.get('date')})")
    return exports
