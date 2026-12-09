"""The lantern prepare command: build every part of the input package and write MANIFEST.json."""

import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time

from lantern import __version__
from lantern.config import LANGUAGE_EXTENSIONS, load_config
from lantern.prepare import buildinfo, checks, digest, documents, evidence, history, skeleton, testcases
from lantern.prepare.util import (IndexView, dumps, git, settings, sha256_file, sha256_json, tracked_files,
                                  tree_hashes, write_json, write_text)

FORMAT = "lantern-prepare 1"

# part -> what it is, and the steps of docs/knowledge-agent-instructions.md section 8 that read it
PARTS = {
    "index.sqlite": ("the index database (lantern index)", [1, 2, 10, 11, 13, 14]),
    "index.log": ("the full log of the indexing run, every warning included", [1]),
    "skeleton": ("inventory, declarations, dependency matrices and cycles, entry points and run paths, types "
                 "crossing modules, candidate edges the index lacks, outlines of long functions, labelled comments (TODO, "
                 "FIXME, NOTE, ...)", [2, 3]),
    "build": ("targets and their sources, tests and their targets, generated headers and their templates", [2, 4]),
    "docs": ("document sections with anchors and dates, paths and code names documents mention with whether they "
             "resolve, LaTeX labels with their text, symbol tables, code lines that cite a label, records", [2, 4]),
    "history": ("all commits, mass commits marked; per file its commits without mass commits and the records and "
                "documents that name it", [4, 10]),
    "tests": ("test cases with names and tags, what each calls, files each reaches, reference files used", [4, 6, 13]),
    "evidence": ("utility hubs, file graph, graph clusters with their signals, change coupling, test co-coverage, "
                 "centrality of functions and files", [4, 5, 6, 10]),
    "digest": ("a ranked summary capped near [prepare] digest_tokens, with pointers into the data", [2, 3, 4]),
    "stats.json": ("project statistics", [15]),
    "estimate.json": ("items and estimated tokens per step", [1]),
    "checks": ("checks.json: the fixed thresholds, weights and commands of lantern checks (step 6 gates, step 10 "
               "coverage, step 13 cross-checks, step 14 audit, step 15 questions) and the hash of their code",
               [6, 10, 13, 14, 15]),
}
LATER = {
    "packs": "written by lantern packs (phase 2, after step 9): packs/ and the digests for steps 10 to 16",
}


def _version(cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        return (out.stdout or out.stderr).strip().split("\n")[0] or None
    except (OSError, subprocess.SubprocessError):
        return None


def _index_inputs(repo, cfg):
    from lantern.index import collect_files

    files = []
    for p in collect_files(repo, cfg):
        files.append([p, sha256_file(os.path.join(repo, p))])
    conf = json.loads(cfg.to_json())
    conf.pop("source", None)
    conf.pop("llm", None)
    conf.pop("build", None)
    comp = cfg.compdb if os.path.isabs(cfg.compdb or "") else os.path.join(repo, cfg.compdb or "")
    return {"files": sha256_json(files), "config": sha256_json(conf), "lantern": __version__,
            "compdb": sha256_file(comp) if cfg.compdb and os.path.isfile(comp) else None}, dict(files)


def _index_matches(db_path, head, current):
    """None when the index database holds HEAD with the files as they are now, else the reason it does not."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = db.execute("SELECT id FROM commits WHERE hash=? ORDER BY id DESC LIMIT 1", (head,)).fetchone()
        if row is None:
            have = [r[0][:12] for r in db.execute("SELECT hash FROM commits ORDER BY id")]
            return f"it holds commits {', '.join(have)}, not HEAD {head[:12]}"
        stored = dict(db.execute("SELECT path, sha256 FROM files WHERE commit_id=?", (row[0],)).fetchall())
    finally:
        db.close()
    diff = sorted(set(stored) ^ set(current)) + sorted(p for p in set(stored) & set(current) if stored[p] != current[p])
    return f"{len(diff)} files differ from the working tree (first: {diff[0]})" if diff else None


def _make_index(repo, out, cfg, config_path, head, index, since_dir, old, inputs, current, log):
    db_path, log_path = os.path.join(out, "index.sqlite"), os.path.join(out, "index.log")
    lines = []
    if index:
        why = _index_matches(index, head, current)
        if why is None:
            shutil.copyfile(index, db_path)
            write_text(log_path, f"reused {os.path.abspath(index)}: it holds HEAD with the files as they are now\n")
            log(f"index: reused {index}")
            return {"how": "reused --index", "source": os.path.abspath(index)}
        log(f"index: not reusing {index}: {why}")
        lines.append(f"not reusing {os.path.abspath(index)}: {why}")
    if since_dir and old and old.get("parts", {}).get("index.sqlite", {}).get("inputs") == inputs \
            and os.path.exists(os.path.join(since_dir, "index.sqlite")) \
            and _index_matches(os.path.join(since_dir, "index.sqlite"), head, current) is None:
        shutil.copyfile(os.path.join(since_dir, "index.sqlite"), db_path)
        prev = os.path.join(since_dir, "index.log")
        if os.path.exists(prev):
            shutil.copyfile(prev, log_path)  # the log of the run that made it
        log("index: reused from the --since package")
        return {"how": "reused --since", "source": os.path.abspath(since_dir)}
    from lantern.index import run_index

    def cap(m):
        lines.append(m)
        log("  " + m)

    run_index(repo, None, db_path, config_path, log=cap, max_warnings=None, overrides={"compdb_required": True})
    write_text(log_path, "\n".join(lines) + "\n")
    return {"how": "indexed"}


def _stale(old_dir, out, ix, s, cases):
    """Items whose inputs changed since the old package, with the items that depend on them."""
    def load(rel, default):
        p = os.path.join(old_dir, rel)
        if not os.path.exists(p):
            return default
        with open(p, encoding="utf-8") as f:
            if rel.endswith(".jsonl"):
                return [json.loads(x) for x in f if x.strip()]
            return json.load(f)

    def new(rel):
        with open(os.path.join(out, rel), encoding="utf-8") as f:
            if rel.endswith(".jsonl"):
                return [json.loads(x) for x in f if x.strip()]
            return json.load(f)

    o_inv = {r["path"]: r["sha256"] for r in load("skeleton/inventory.json", [])}
    n_inv = {r["path"]: r["sha256"] for r in new("skeleton/inventory.json")}
    changed = sorted(p for p in set(o_inv) & set(n_inv) if o_inv[p] != n_inv[p])
    added, removed = sorted(set(n_inv) - set(o_inv)), sorted(set(o_inv) - set(n_inv))
    touched = set(changed) | set(added) | set(removed)
    # every include, call and use, hubs and tests included; removed files' edges come from the old index
    edges = set(evidence.file_edges(ix, s, virtual=True))  # a virtual call depends on the overrides
    old_db = os.path.join(old_dir, "index.sqlite")
    if removed and os.path.exists(old_db):
        old_ix = IndexView(old_db)
        edges |= {e for e in evidence.file_edges(old_ix, s, virtual=True) if e[0] in removed or e[1] in removed}
        old_ix.db.close()
    dependents = sorted({a if b in touched else b for a, b in edges if (a in touched) != (b in touched)})
    o_docs = {r["path"]: r.get("sha256") for r in load("docs/documents.json", [])}
    n_docs = {r["path"]: r.get("sha256") for r in new("docs/documents.json")}
    docs_changed = sorted(p for p in set(o_docs) | set(n_docs) if o_docs.get(p) != n_docs.get(p))
    o_lab = {r["label"]: r.get("text") for r in load("docs/labels.jsonl", [])}
    n_lab = {r["label"]: r.get("text") for r in new("docs/labels.jsonl")}
    labels = sorted(k for k in set(o_lab) | set(n_lab) if o_lab.get(k) != n_lab.get(k))
    tests = sorted(f"{c['path']}:{c['line']} {c['name']}" for c in cases if touched & set(c["reaches_files"])
                   or c["path"] in touched)
    why = []
    if added or removed:
        why.append(f"files added or removed (moved): {len(added)} added, {len(removed)} removed")
    o_me = {(e["from"], e["to"]) for e in (load("skeleton/deps.json", {}).get("module") or {}).get("edges", [])}
    n_me = {(e["from"], e["to"]) for e in new("skeleton/deps.json")["module"]["edges"]}
    if o_me != n_me:
        why.append("module edges changed: " + ", ".join(f"{a} -> {b}" for a, b in sorted(o_me ^ n_me)[:10]))
    o_cl = sorted(sorted(c["files"]) for c in load("evidence/clusters.json", {}).get("clusters", []))
    n_cl = sorted(sorted(c["files"]) for c in new("evidence/clusters.json")["clusters"])
    if o_cl != n_cl:
        why.append(f"graph clusters' members changed ({len(o_cl)} clusters before, {len(n_cl)} now; "
                   "evidence/clusters.json)")
    return {"structure_changed": bool(why), "structure_why": why,
            "files_changed": changed, "files_added": added, "files_removed": removed,
            "files_depending_on_them": [p for p in dependents if p not in touched],
            "documents_changed": docs_changed, "labels_changed": labels, "test_cases_reaching_them": tests}


def check_out(repo, out, cfg):
    """Refuse an --out that is the repository or holds it, one inside the repository that lantern.toml does not
    exclude, and a non-empty directory that is not a package."""
    o = os.path.realpath(out)
    if o == repo or repo.startswith(o.rstrip(os.sep) + os.sep):
        raise SystemExit(f"lantern prepare: --out {out} is the repository or contains it")
    if o.startswith(repo + os.sep):
        rel = os.path.relpath(o, repo).replace(os.sep, "/")
        if not cfg.excluded(rel + "/MANIFEST.json"):
            raise SystemExit(f"lantern prepare: --out {out} is inside the repository and not excluded ([paths] "
                             f"exclude in lantern.toml); the package would be read as input")
    if os.path.isdir(o) and os.listdir(o):
        try:
            with open(os.path.join(o, "MANIFEST.json"), encoding="utf-8") as f:
                ok = str(json.load(f).get("format", "")).startswith("lantern-prepare")
        except (OSError, ValueError):
            ok = False
        if not ok:
            raise SystemExit(f"lantern prepare: --out {out} is not empty and holds no lantern-prepare MANIFEST.json")
    elif os.path.exists(o) and not os.path.isdir(o):
        raise SystemExit(f"lantern prepare: --out {out} is a file")


def prepare(repo, out, config_path=None, since=None, index=None, log=print, compdb=None):
    t_start = time.time()
    repo = os.path.realpath(repo)
    out = os.path.abspath(out)
    if since and os.path.realpath(since) == os.path.realpath(out):
        raise SystemExit("lantern prepare: --since must name another package than --out")
    cfg = load_config(repo, config_path, compdb=compdb)
    check_out(repo, out, cfg)
    from lantern import comments

    comments.configure(cfg.comments, cfg.comment_labels)
    s = settings(cfg)
    os.makedirs(out, exist_ok=True)
    keep_index = os.path.join(out, ".index-to-reuse.sqlite")
    if index and os.path.realpath(index).startswith(os.path.realpath(out) + os.sep):
        shutil.copyfile(index, keep_index)  # the old package's index: read it before the package is cleaned
        index = keep_index
    for name in list(PARTS) + ["MANIFEST.json", "packs"]:
        p = os.path.join(out, name)
        if os.path.isdir(p):
            shutil.rmtree(p)
        elif os.path.exists(p):
            os.remove(p)
    old = None
    if since:
        with open(os.path.join(since, "MANIFEST.json"), encoding="utf-8") as f:
            old = json.load(f)
    head = (git(repo, "rev-parse", "HEAD") or "").strip()
    times = {}

    def lap(name, t):
        times[name] = round(time.time() - t, 2)

    t = time.time()
    idx_inputs, current = _index_inputs(repo, cfg)
    try:
        idx = _make_index(repo, out, cfg, config_path, head, index, since, old, idx_inputs, current, log)
    finally:
        if os.path.exists(keep_index):
            os.remove(keep_index)
    lap("index", t)
    ix = IndexView(os.path.join(out, "index.sqlite"), head)
    parsed = {sym["file_id"] for sym in ix.symbols.values()}
    for f in ix.files.values():  # a file the C/C++ indexer parsed (an included .inc) takes C++ comment rules
        lang = f["language"] if f["language"] in LANGUAGE_EXTENSIONS or f["id"] not in parsed else "cpp"
        comments.register(f["path"], lang, f["text"])
    tracked = tracked_files(repo, cfg)
    ixfp = ix.fingerprint()
    s_hash = sha256_json(s)

    t = time.time()
    hist = history.collect(repo, tracked, s)
    lap("history_log", t)
    t = time.time()
    binfo = buildinfo.build(repo, out, cfg, s, ix, tracked, log)
    lap("build", t)
    t = time.time()
    g = skeleton.Graph(ix, s)
    sk = skeleton.build(out, ix, g, s, binfo, log)
    lap("skeleton", t)
    t = time.time()
    docs = documents.build(repo, out, tracked, ix, cfg, s, hist, log)
    lap("docs", t)
    t = time.time()
    history.write(out, hist, docs, tracked, log)
    lap("history", t)
    t = time.time()
    res = documents.Resolver(tracked, ix, s)
    cases = testcases.build(out, ix, g, s, res, binfo, log)
    lap("tests", t)
    t = time.time()
    ev = evidence.build(out, ix, g, s, hist, cases, sk["entry_points"], log)
    lap("evidence", t)
    t = time.time()
    st = digest.stats(ix, sk, ev, docs, hist, cases, binfo)
    write_json(os.path.join(out, "stats.json"), st)
    dtok = digest.digest(ix, sk, ev, docs, hist, cases, binfo, st, s["digest_tokens"], out)
    est = digest.estimate(ix, sk, docs, cases, dtok)
    write_json(os.path.join(out, "estimate.json"), est)
    lap("digest_stats_estimate", t)
    log(f"digest: {dtok} tokens (cap {s['digest_tokens']})")
    checks.write(out)

    # inputs per part
    doc_inputs = sha256_json([[r["path"], r["sha256"]] for r in docs["documents"]])
    bdir = buildinfo.find_build_dir(repo, cfg, s)
    build_files = []
    if bdir and os.path.isdir(bdir):
        for dpath, dirs, names in os.walk(bdir):
            dirs[:] = sorted(x for x in dirs if x not in ("CMakeFiles", "_deps"))
            rel = os.path.relpath(dpath, bdir)
            for n in sorted(names):
                if n == "CTestTestfile.cmake" or (rel.endswith(os.path.join("api", "v1", "reply")) and n.startswith("index-")):
                    build_files.append([os.path.join(rel, n), sha256_file(os.path.join(dpath, n))])
    inputs = {
        "index.sqlite": idx_inputs, "index.log": idx_inputs,
        "skeleton": {"index": ixfp, "settings": s_hash, "build": sha256_json(build_files)},
        "build": {"build_tree": sha256_json(build_files), "compdb": idx_inputs["compdb"], "settings": s_hash},
        "docs": {"documents": doc_inputs, "index": ixfp, "settings": s_hash},
        "history": {"head": head, "documents": doc_inputs, "settings": s_hash},
        "tests": {"index": ixfp, "settings": s_hash, "build": sha256_json(build_files)},
        "evidence": {"index": ixfp, "head": head, "settings": s_hash},
        "digest": {"index": ixfp, "head": head, "documents": doc_inputs, "settings": s_hash},
        "stats.json": {"index": ixfp, "head": head, "documents": doc_inputs},
        "estimate.json": {"index": ixfp, "documents": doc_inputs},
        "checks": {"code": checks.code_hash()},
    }
    parts = {}
    for name, (what, steps) in PARTS.items():
        outs = tree_hashes(out, name) if os.path.exists(os.path.join(out, name)) else {}
        parts[name] = {"what": what, "steps": steps, "inputs": inputs[name], "outputs": outs,
                       "hash": sha256_json(outs)}
    parts["index.sqlite"]["content"] = ixfp
    parts["index.sqlite"]["note"] = ("the file holds the time it was indexed, so its bytes differ between runs; "
                                     "content is a hash of what it holds")
    parts["index.sqlite"]["made"] = idx
    parts["index.log"]["note"] = "a log: the order of its progress lines and their seconds vary between runs"
    parts["build"]["status"] = binfo["status"]
    manifest = {
        "format": FORMAT,
        "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "repo": {"path": repo, "commit": head, "branch": (git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "").strip(),
                 "files_differing_from_commit": sorted(hist["modified"]), "shallow": hist["shallow"]},
        "config": {"path": cfg.source or None, "sha256": sha256_file(cfg.source) if cfg.source else None,
                   "prepare_settings": s},
        "tools": {"lantern": __version__, "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
                  "git": _version(["git", "--version"]), "indexer": ix.indexer,
                  "cmake": _build_cmake(out)},
        "parts": parts,
        "later": LATER,
        "not_produced": {
            "skeleton/inputs": "where input parameters are read needs the project's keys: step 2 searches files.text "
                               "for them, or the project's facts plugin gives them",
            "docs/glossary": "symbol tables other than the [math] anchors file are not read",
        },
        "digest_tokens": dtok,
        "timings_seconds": times | {"total": round(time.time() - t_start, 2)},
    }
    if old is not None:
        changed = sorted(k for k, v in parts.items() if old.get("parts", {}).get(k, {}).get("hash") != v["hash"]
                         and k not in ("index.sqlite", "index.log"))
        if old.get("parts", {}).get("index.sqlite", {}).get("content") != ixfp:
            changed = sorted(set(changed) | {"index.sqlite"})
        stale = _stale(since, out, ix, s, cases)
        steps = sorted({st_ for k in changed for st_ in PARTS[k][1]}
                       | ({10, 11, 13, 14} if any(stale[k] for k in ("files_changed", "files_added", "files_removed"))
                          else set()))
        if not stale["structure_changed"]:  # the concept design (steps 1 to 6) stands; only the later steps
            steps = [x for x in steps if x > 6]
        manifest["since"] = {"package": os.path.abspath(since), "commit": old.get("repo", {}).get("commit"),
                             "parts_changed": changed, "stale": stale, "steps_to_rerun": steps,
                             "rule": "parts are recomputed; a part is changed when its output hashes differ; files "
                                     "changed, added or removed are stale with the files that call, include or use "
                                     "them or are used by them (one level, hubs and tests included) and the test "
                                     "cases that reach them (calls through virtual methods included); steps 1 to 6 "
                                     "are listed only when the structure changed (files added, removed or moved, "
                                     "module edges, graph clusters' members), with the reasons in "
                                     "stale.structure_why"}
    ix.db.close()
    with open(os.path.join(out, "MANIFEST.json"), "w", encoding="utf-8") as f:
        f.write(dumps(manifest))
    log(f"package written to {out} in {time.time() - t_start:.1f}s")
    return manifest


def _build_cmake(out):
    p = os.path.join(out, "build", "build.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f).get("cmake")
    return None
