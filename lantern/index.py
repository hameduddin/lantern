"""'lantern index': collect files, run a backend, load everything into SQLite."""

import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
import time

from lantern import backends, plugins
from lantern.backends import go_backend, java_backend, python_backend, ts_backend
from lantern.backends import rust as rust_backend
from lantern.config import CXX, DATA_LANGUAGES, TS_JS, load_config
from lantern.model import IndexData, RelRec

SCHEMA = os.path.join(os.path.dirname(__file__), "schema.sql")


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    with open(SCHEMA) as f:
        db.executescript(f.read())
    return db


def git(repo, *args):
    try:
        out = subprocess.run(["git", "-C", repo, *args], capture_output=True, check=True)
        return out.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        return None


def git_blob_id(data: bytes):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def collect_files(repo, cfg):
    tracked = git(repo, "ls-files", "-z")
    if tracked is not None:
        others = git(repo, "ls-files", "-z", "--others", "--exclude-standard") or ""
        paths = [p for p in (tracked + others).split("\0") if p]
    else:
        paths = []
        for d, dirs, names in os.walk(repo):
            dirs[:] = [x for x in dirs if not x.startswith(".")
                       and not os.path.isfile(os.path.join(d, x, "CACHEDIR.TAG"))]
            for n in names:
                paths.append(os.path.relpath(os.path.join(d, n), repo).replace(os.sep, "/"))
    from lantern.prepare.util import drop_packages

    paths = drop_packages(repo, paths)
    return sorted(p for p in set(paths) if cfg.wanted(p) and os.path.isfile(os.path.join(repo, p)))


def run_index(repo, compdb=None, db_path="lantern.sqlite", config_path=None, log=print, overrides=None,
              max_warnings=20, commit_hash=None, commit_branch=None, project_root=None):
    """Index repo into db_path. max_warnings: how many backend warnings to log (None: all).
    commit_hash / commit_branch / project_root allow indexing an extracted git archive without a .git dir."""
    repo = os.path.realpath(repo)
    cfg = load_config(repo, config_path, compdb)
    for k, v in (overrides or {}).items():
        setattr(cfg, k, v)
    if compdb:
        cfg.compdb = os.path.abspath(compdb)
    log(f"project {cfg.name} at {repo}" + (f" (config {cfg.source})" if cfg.source else ""))
    plugin = plugins.load(cfg.plugin, repo, os.path.dirname(cfg.source) if cfg.source else None)
    files = collect_files(repo, cfg)
    log(f"{len(files)} files to store")
    if not files and "rust" not in cfg.languages and os.path.isfile(os.path.join(repo, "Cargo.toml")):
        log('hint: found Cargo.toml; add languages = ["rust"] under [index] in lantern.toml')
    if not files and "go" not in cfg.languages and os.path.isfile(os.path.join(repo, "go.mod")):
        log('hint: found go.mod; add languages = ["go"] under [index] in lantern.toml')
    if not files and "java" not in cfg.languages and (
        os.path.isfile(os.path.join(repo, "pom.xml"))
        or os.path.isfile(os.path.join(repo, "build.gradle"))
        or os.path.isfile(os.path.join(repo, "build.gradle.kts"))
    ):
        log('hint: found pom.xml/build.gradle; add languages = ["java"] under [index] in lantern.toml')
    if not files and "swift" not in cfg.languages and os.path.isfile(os.path.join(repo, "Package.swift")):
        log('hint: found Package.swift; add languages = ["swift"] under [index] in lantern.toml')
    if not files and not any(lang in TS_JS for lang in cfg.languages) and os.path.isfile(os.path.join(repo, "package.json")):
        log('hint: found package.json; add languages = ["typescript", "javascript"] under [index] in lantern.toml')
    if not files and "python" not in cfg.languages and os.path.isfile(os.path.join(repo, "pyproject.toml")):
        log('hint: found pyproject.toml; add languages = ["python"] under [index] in lantern.toml')
    t0 = time.time()
    data = None
    early_warnings = []
    if any(lang in CXX for lang in cfg.languages):
        cxx_files = [p for p in files if cfg.language_of(p) in CXX]
        if cxx_files:
            other_langs = any(lang not in CXX and lang not in DATA_LANGUAGES for lang in cfg.languages)
            try:
                backend = backends.choose(cfg, log)
            except SystemExit as exc:
                if not other_langs:
                    raise
                msg = str(exc).strip() or "C/C++ indexer unavailable"
                early_warnings.append(f"skipping C/C++ ({len(cxx_files)} files): {msg}")
            else:
                log(f"indexer: {backend.name}")
                data = backend.run(repo, cfg, cxx_files, log)
    if "python" in cfg.languages:
        py_files = [p for p in files if cfg.language_of(p) == "python"]
        if py_files:
            py = python_backend.run(repo, cfg, py_files, log)
            data = py if data is None else merge(data, py)
    if any(lang in TS_JS for lang in cfg.languages):
        ts_files = [p for p in files if cfg.language_of(p) in TS_JS]
        if ts_files:
            ts = ts_backend.run(repo, cfg, ts_files, log)
            data = ts if data is None else merge(data, ts)
    if "rust" in cfg.languages:
        rs_files = [p for p in files if cfg.language_of(p) == "rust"]
        if rs_files:
            rs = rust_backend.run(repo, cfg, rs_files, log)
            data = rs if data is None else merge(data, rs)
    if "go" in cfg.languages:
        go_files = [p for p in files if cfg.language_of(p) == "go"]
        if go_files:
            go = go_backend.run(repo, cfg, go_files, log)
            data = go if data is None else merge(data, go)
    if "java" in cfg.languages:
        java_files = [p for p in files if cfg.language_of(p) == "java"]
        if java_files:
            jv = java_backend.run(repo, cfg, java_files, log)
            data = jv if data is None else merge(data, jv)
    if "swift" in cfg.languages:
        swift_files = [p for p in files if cfg.language_of(p) == "swift"]
        if swift_files:
            from lantern.backends import swift_backend

            sw = swift_backend.run(repo, cfg, swift_files, log)
            data = sw if data is None else merge(data, sw)
    if any(lang in DATA_LANGUAGES for lang in cfg.languages):
        cfg_files = [p for p in files if cfg.language_of(p) in DATA_LANGUAGES]
        if cfg_files:
            from lantern.backends import config_backend

            cf = config_backend.run(repo, cfg, cfg_files, log)
            data = cf if data is None else merge(data, cf)
    if data is None:
        data = IndexData(indexer="none")
    if early_warnings:
        data.warnings = early_warnings + data.warnings
    shown = data.warnings if max_warnings is None else data.warnings[:max_warnings]
    for w in shown:
        log("warning: " + w)
    if len(data.warnings) > len(shown):
        log(f"... {len(data.warnings) - len(shown)} more warnings")

    if commit_hash is not None:
        head = commit_hash.strip()
        branch = commit_branch
        blobs = None
    else:
        head = (git(repo, "rev-parse", "HEAD") or "").strip()
        branch = commit_branch if commit_branch is not None else ((git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None)
        blobs = {}
        if head:
            for line in (git(repo, "ls-tree", "-r", "-z", "HEAD") or "").split("\0"):
                if "\t" in line:
                    meta, path = line.split("\t", 1)
                    blobs[path] = meta.split()[2]

    stored_root = repo if project_root is None else project_root
    db = connect(db_path)
    with db:
        db.execute("INSERT INTO projects (name, root, config) VALUES (?,?,?) "
                   "ON CONFLICT(name) DO UPDATE SET root=excluded.root, config=excluded.config",
                   (cfg.name, stored_root, cfg.to_json()))
        project_id = db.execute("SELECT id FROM projects WHERE name=?", (cfg.name,)).fetchone()[0]
        db.execute("DELETE FROM commits WHERE project_id=? AND hash=?", (project_id, head))
        now = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
        cur = db.execute("INSERT INTO commits (project_id, hash, dirty, branch, indexed_at, indexer) "
                         "VALUES (?,?,?,?,?,?)", (project_id, head, 0, branch, now, data.indexer))
        commit_id = cur.lastrowid
        counts = load(db, commit_id, repo, cfg, plugin, files, blobs, data)
        dirty = db.execute("SELECT COUNT(*) FROM files WHERE commit_id=? AND modified=1",
                           (commit_id,)).fetchone()[0]
        db.execute("UPDATE commits SET dirty=? WHERE id=?", (1 if dirty else 0, commit_id))
        ctx = plugins.Context(repo, cfg, db, commit_id)
        counts["facts"] = counts.get("facts", 0) + plugins.run_facts(plugin, ctx, log)
    db.execute("ANALYZE")
    db.close()
    log(f"commit {head or '(no git)'}" + (f", {dirty} files differ from it" if dirty else ""))
    log("loaded: " + ", ".join(f"{k} {v}" for k, v in counts.items()) + f" in {time.time() - t0:.0f}s")
    return counts


def merge(a, b):
    """Merge IndexData from two backends (e.g. multi-language repositories)."""
    a.indexer = f"{a.indexer} + {b.indexer}"
    for rec in b.symbols.values():
        a.add_symbol(rec)
    a.occurrences |= b.occurrences
    a.relationships |= b.relationships
    a.paths |= b.paths
    a.warnings += b.warnings
    a.statements.update(b.statements)
    a.facts += b.facts
    return a


def load(db, commit_id, repo, cfg, plugin, files, blobs, data):
    module_fn = getattr(plugin, "module_of", None) if plugin else None
    module_ids = {}
    file_ids = {}
    texts = {}
    for path in files:
        with open(os.path.join(repo, path), "rb") as f:
            raw = f.read()
        text = raw.decode("utf-8", "replace")
        texts[path] = text.split("\n")
        mod = (module_fn(path) if module_fn else None) or cfg.module_of(path)
        if mod not in module_ids:
            module_ids[mod] = db.execute("INSERT INTO modules (commit_id, name) VALUES (?,?)",
                                         (commit_id, mod)).lastrowid
        blob = git_blob_id(raw)
        modified = 0 if blobs is None else (0 if blobs.get(path) == blob else 1)
        file_ids[path] = db.execute(
            "INSERT INTO files (commit_id, module_id, path, language, sha256, git_blob, modified, "
            "line_count, text) VALUES (?,?,?,?,?,?,?,?,?)",
            (commit_id, module_ids[mod], path, cfg.language_of(path), hashlib.sha256(raw).hexdigest(),
             blob, modified, text.count("\n") + (0 if text.endswith("\n") else 1), text)).lastrowid

    sym_ids = {}
    rows = []
    for key, s in data.symbols.items():
        if s.path not in file_ids:
            continue
        rows.append(s)
    for s in rows:
        code = _slice(texts[s.path], s.start, s.end)
        sym_ids[s.key] = db.execute(
            "INSERT INTO symbols (commit_id, key, name, qualified_name, display_name, kind, file_id, "
            "start_line, start_col, end_line, end_col, name_line, name_col, is_defined, signature, "
            "documentation, code_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (commit_id, s.key, s.name, s.qualified_name, s.display_name, s.kind, file_ids[s.path],
             s.start[0], s.start[1], s.end[0], s.end[1], s.name_pos[0], s.name_pos[1],
             1 if s.is_definition else 0, s.signature, s.documentation,
             hashlib.sha256(code.encode()).hexdigest())).lastrowid
    db.executemany("UPDATE symbols SET parent_id=? WHERE id=?",
                   [(sym_ids[s.parent_key], sym_ids[s.key]) for s in rows
                    if s.parent_key in sym_ids and s.parent_key != s.key])

    # innermost enclosing symbol by extent, for occurrences the backend left without one
    enclosers = {}
    for s in rows:
        if s.is_definition and s.kind != "namespace" and s.start[0] < s.end[0]:
            enclosers.setdefault(s.path, []).append((s.start, s.end, s.key))
    for v in enclosers.values():
        v.sort()

    def enclosing(path, line, col):
        best = None
        for st, en, key in enclosers.get(path, ()):
            if st > (line, col):
                break
            if (line, col) <= en:
                best = key
        return best

    occ = []
    for o in data.occurrences:
        sid = sym_ids.get(o.key)
        if sid is None or o.path not in file_ids:
            continue
        enc = o.enclosing_key if o.enclosing_key in sym_ids else None
        if enc is None and o.role == "reference":
            enc = enclosing(o.path, o.start_line, o.start_col)
            if enc is not None and enc != o.key:  # e.g. a macro expanded inside a function
                data.relationships.add(RelRec("uses", enc, o.key, site_path=o.path,
                                              site_line=o.start_line, site_col=o.start_col))
        occ.append((commit_id, sid, file_ids[o.path], o.start_line, o.start_col, o.end_line, o.end_col,
                    o.role, sym_ids.get(enc)))
    occ.sort(key=lambda r: (r[2], r[3], r[4]))
    db.executemany("INSERT INTO occurrences (commit_id, symbol_id, file_id, start_line, start_col, "
                   "end_line, end_col, role, enclosing_id) VALUES (?,?,?,?,?,?,?,?,?)", occ)

    rels = []
    for r in data.relationships:
        src = sym_ids.get(r.src_key) if r.src_key else None
        dst = sym_ids.get(r.dst_key) if r.dst_key else None
        if r.kind == "includes":
            if r.src_path in file_ids and r.dst_path in file_ids:
                rels.append((commit_id, r.kind, None, None, file_ids[r.src_path], file_ids[r.dst_path],
                             file_ids[r.site_path], r.site_line, r.site_col))
            continue
        if src is None or dst is None or src == dst:
            continue
        rels.append((commit_id, r.kind, src, dst, None, None, file_ids.get(r.site_path), r.site_line,
                     r.site_col))
    rels.sort(key=lambda r: (r[1], r[2] or 0, r[3] or 0))
    db.executemany("INSERT INTO relationships (commit_id, kind, src_symbol_id, dst_symbol_id, "
                   "src_file_id, dst_file_id, site_file_id, site_line, site_col) "
                   "VALUES (?,?,?,?,?,?,?,?,?)", rels)
    st = []
    for (path, key), items in getattr(data, "statements", {}).items():
        sid = sym_ids.get(key)
        if sid is None or path not in file_ids:
            continue
        for i, (a, b, kind, parent, parts) in enumerate(items):
            st.append((commit_id, file_ids[path], sid, i, a, b, kind, parent, json.dumps(parts, separators=(",", ":"))))
    db.executemany("INSERT INTO statements (commit_id, file_id, symbol_id, idx, start_line, end_line, kind, "
                   "parent_idx, parts) VALUES (?,?,?,?,?,?,?,?,?)", st)
    fact_rows = []
    for ft in getattr(data, "facts", ()):
        fid = file_ids.get(ft.path) if ft.path else None
        sid = sym_ids.get(ft.symbol_key) if ft.symbol_key else None
        if ft.path and fid is None:
            continue
        if ft.symbol_key and sid is None:
            continue
        fact_rows.append((commit_id, sid, fid, ft.line, ft.kind, ft.value, ft.source or data.indexer))
    db.executemany("INSERT INTO facts (commit_id, symbol_id, file_id, line, kind, value, source) "
                   "VALUES (?,?,?,?,?,?,?)", fact_rows)
    return {"files": len(file_ids), "modules": len(module_ids), "symbols": len(sym_ids),
            "occurrences": len(occ), "relationships": len(rels), "statements": len(st),
            "facts": len(fact_rows)}


def _slice(lines, start, end):
    (sl, sc), (el, ec) = start, end
    if not (1 <= sl <= len(lines)):
        return ""
    if sl == el:
        return lines[sl - 1][sc - 1: ec - 1]
    out = [lines[sl - 1][sc - 1:]] + lines[sl: el - 1]
    if el <= len(lines):
        out.append(lines[el - 1][: ec - 1])
    return "\n".join(out)
