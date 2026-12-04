"""Command line: lantern index | prepare | packs | checks | build-db | build | reanchor | stamp | check | fill-regions | serve | info."""

import argparse
import os
import sys


def main(argv=None):
    ap = argparse.ArgumentParser(prog="lantern", description="Index a code base into SQLite and explore it.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("index", help="index a repository")
    p.add_argument("repo", help="repository root")
    p.add_argument("--compdb", help="compile_commands.json (overrides lantern.toml)")
    p.add_argument("--db", default="lantern.sqlite", help="SQLite file to write (default lantern.sqlite)")
    p.add_argument("--config", help="lantern.toml to use instead of <repo>/lantern.toml")
    p.add_argument("--jobs", type=int, default=0, help="parallel parse workers (default: cpu count)")
    p.add_argument("--indexer", choices=["auto", "scip-clang", "libclang"], help="override index.indexer")

    p = sub.add_parser("prepare", help="write the knowledge agent's input package (index, skeleton, docs, history, ...)")
    p.add_argument("repo", help="repository root")
    p.add_argument("--config", help="lantern.toml to use instead of <repo>/lantern.toml")
    p.add_argument("--out", required=True, help="package directory to write")
    p.add_argument("--since", help="an earlier package: list what is stale and the steps to rerun")
    p.add_argument("--index", help="index database to reuse when it holds HEAD with the files as they are now")

    p = sub.add_parser("packs", help="write the context packs of phase 2 into a package (and the digests for steps 10 to 16)")
    p.add_argument("package", help="package directory (lantern prepare)")
    p.add_argument("--knowledge", help="knowledge directory: batches by concept, each file with its concept and layer")
    p.add_argument("--style", help="the style card (Markdown), put at the top of every pack")
    p.add_argument("--pack-tokens", type=int, required=True, help="pack size in tokens (characters / 4)")
    p.add_argument("--pilot", action="store_true", help="pilot packs (step 9) for --files, in packs/pilot-<N>/")
    p.add_argument("--files", help="comma-separated paths, or @file with one path per line (with --pilot)")
    p.add_argument("--batch-files", type=int, default=20, help="files per batch (default 20)")

    p = sub.add_parser("checks", help="run one of the package's fixed checks; prints a JSON result, exit 1 on failure")
    p.add_argument("package", help="package directory (lantern prepare)")
    p.add_argument("name", choices=["concepts", "roundtrip-sample", "roundtrip-score", "coverage", "crosscheck",
                                    "audit-sample", "audit-score", "questions", "questions-score"])
    p.add_argument("--knowledge", help="knowledge directory")
    p.add_argument("--findings", help="JSON list of miss ids (or {id: reason}) recorded as findings about the project")
    p.add_argument("--added-edges", help="JSON rows {from, to} (paths or qualified names): the added edges of step 3")
    p.add_argument("--sections", help="JSON rows {doc, anchor, kind, no_code}: the section table of step 4b")
    p.add_argument("--seed", type=int, default=1, help="random seed of a sample (default 1)")
    p.add_argument("--dir", help="roundtrip-sample: directory for the goldfish-NNN.json batches and key.json")
    p.add_argument("--goldfish-files", type=int, default=50, help="roundtrip-sample: files per goldfish batch (default 50)")
    p.add_argument("--key", help="roundtrip-score: key.json")
    p.add_argument("--answers", help="the goldfish's answers, JSON {id: answer}; roundtrip-score takes one file per "
                   "goldfish batch, separated by commas")
    p.add_argument("--only", help="coverage: the files to check (JSON list or one path per line)")
    p.add_argument("--verified", help="audit-sample: verified notes (work/14-verify.json: rows with key)")
    p.add_argument("--verdicts", help="audit-score: JSON {note id: correct | error}")
    p.add_argument("--sample", help="audit-score: the audit-sample result (--out of audit-sample)")
    p.add_argument("--claims", help="audit-score: JSON {path: [{claim, stated}]} of the two-sided check")
    p.add_argument("--inputs", help="questions: JSON rows {key, path, line} of 02-inputs")
    p.add_argument("--questions", help="questions-score: the questions result")
    p.add_argument("--out", help="write the JSON result here instead of standard output")

    p = sub.add_parser("serve", help="serve the web page for an index")
    p.add_argument("--db", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--commit", help="commit hash prefix to show (default: the latest indexed)")

    p = sub.add_parser("build-db", help="index database + knowledge files + math notes -> knowledge database")
    p.add_argument("--index", required=True, help="index database (lantern index)")
    p.add_argument("--knowledge", required=True, help="knowledge directory (<repo>/docs/lantern)")
    p.add_argument("--math", help="directory with the LaTeX notes (.tex, macros.tex, anchors.tsv, the .aux of the PDF)")
    p.add_argument("--pdf", help="the notes PDF to link to (default: [math] pdf of lantern.toml, relative to --math)")
    p.add_argument("--out", required=True, help="knowledge database to write")
    p.add_argument("--commit", help="commit hash prefix to take from the index (default: the latest indexed)")
    p.add_argument("--config", help="lantern.toml (default: the repository's, else the knowledge directory's)")

    p = sub.add_parser("build", help="write one self-contained HTML file from a knowledge database")
    p.add_argument("--db", required=True, help="knowledge database (lantern build-db)")
    p.add_argument("--out", required=True, help="HTML file to write")
    p.add_argument("--cache", help="cache directory for rendered equations (default: .lantern-cache/math next to --out)")
    p.add_argument("--dot", help="Graphviz dot binary (default: dot on PATH, then /opt/homebrew/bin/dot)")
    p.add_argument("--texbin", default="/Library/TeX/texbin", help="directory searched first for latex and dvisvgm")
    p.add_argument("--snapshot", action="store_true", help="embed the source files at the commit (Export files); "
                   "the repository must hold the commit")
    p.add_argument("--snapshot-worktree", action="store_true",
                   help="embed the working tree instead (the files git does not ignore, or every file without git; "
                   "never the page, the databases or the cache)")
    p.add_argument("--snapshot-git", action="store_true", help="embed a git bundle of the commit and its history (Export with history)")
    p.add_argument("--embed-db", action="store_true", help="embed the knowledge database (Export knowledge database)")
    p.add_argument("--snapshot-max-mb", type=float, default=50, help="largest the embedded exports may be together (default 50)")
    p.add_argument("--keep-root", action="store_true",
                   help="keep the absolute path of the indexed checkout in the page (links to the working copy; for local use)")
    p.add_argument("--repo", help="repository for --snapshot and --snapshot-git (default: the root recorded in the database)")

    p = sub.add_parser("extract", help="write out the exports embedded in a page and check them against their manifests")
    p.add_argument("page", help="HTML page from lantern build")
    p.add_argument("outdir", help="directory to write to")
    p.add_argument("--force", action="store_true", help="write into a directory that is not empty (files of the same name are replaced)")

    p = sub.add_parser("reanchor", help="move regions and refresh hashes after line shifts")
    p.add_argument("--knowledge", required=True, help="knowledge directory (<repo>/docs/lantern)")
    p.add_argument("--repo", required=True, help="repository whose working copy the knowledge describes")
    p.add_argument("--index", help="index database of the current code (for symbol notes)")
    p.add_argument("--rev", action="append", default=[], help="git revision that holds the old text (repeatable; "
                   "default: the file's recent history)")
    p.add_argument("--dry-run", action="store_true", help="report only; write nothing")

    p = sub.add_parser("stamp", help="write the sha256 of every written note that has none (file, symbol, region)")
    p.add_argument("--knowledge", required=True, help="knowledge directory (<repo>/docs/lantern)")
    p.add_argument("--repo", required=True)
    p.add_argument("--index", required=True)
    p.add_argument("--dry-run", action="store_true", help="report only; write nothing")

    p = sub.add_parser("check", help="validate knowledge files against an index and the math anchors")
    p.add_argument("--knowledge", required=True)
    p.add_argument("--index", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--math", help="directory with anchors.tsv")
    p.add_argument("--config", help="lantern.toml (default: the repository's, else the knowledge directory's)")

    p = sub.add_parser("fill-regions", help="give every uncovered line of every indexed C++ file an auto region")
    p.add_argument("--knowledge", required=True)
    p.add_argument("--index", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--dry-run", action="store_true", help="measure only; write nothing")
    p.add_argument("--config", help="lantern.toml (default: the repository's, else the knowledge directory's)")

    p = sub.add_parser("info", help="print counts for an index")
    p.add_argument("--db", required=True)

    a = ap.parse_args(argv)
    if a.cmd == "index":
        from lantern.index import run_index

        overrides = {k: v for k, v in (("jobs", a.jobs), ("indexer", a.indexer)) if v}
        run_index(a.repo, a.compdb, a.db, a.config, log=lambda m: print(m, flush=True), overrides=overrides)
        return 0
    if a.cmd == "prepare":
        from lantern.prepare import prepare

        for path in (a.since, a.index):
            if path and not os.path.exists(path):
                sys.exit(f"no such file or directory: {path}")
        prepare(a.repo, a.out, config_path=a.config, since=a.since, index=a.index, log=lambda m: print(m, flush=True))
        return 0
    if a.cmd == "packs":
        from lantern.prepare import packs

        files = None
        if a.files:
            if a.files.startswith("@"):
                with open(a.files[1:], encoding="utf-8") as f:
                    files = [x.strip() for x in f if x.strip() and not x.startswith("#")]
            else:
                files = [x.strip() for x in a.files.split(",") if x.strip()]
        packs.run(a.package, knowledge=a.knowledge, style=a.style, pack_tokens=a.pack_tokens, files=files,
                  pilot=a.pilot, batch_files=a.batch_files, log=lambda m: print(m, flush=True))
        return 0
    if a.cmd == "checks":
        from lantern.prepare import checks
        from lantern.prepare.util import dumps

        need = {"concepts": ["knowledge"], "roundtrip-sample": ["knowledge", "dir"], "roundtrip-score": ["key", "answers"],
                "coverage": ["knowledge"], "crosscheck": ["knowledge"], "audit-sample": ["knowledge"],
                "audit-score": ["verdicts", "sample"], "questions": [], "questions-score": ["questions", "answers"]}[a.name]
        missing = [f"--{k.replace('_', '-')}" for k in need if not getattr(a, k)]
        if missing:
            sys.exit(f"lantern checks {a.name}: needs {' '.join(missing)}")
        r = checks.main(a.package, a.name, a)
        text = dumps(r)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(text)
            print(f"{a.name}: {'pass' if r.get('pass') else 'fail'} (result in {a.out})")
        else:
            sys.stdout.write(text)
        return 0 if r.get("pass") else 1
    if a.cmd == "serve":
        from lantern.server import serve

        if not os.path.exists(a.db):
            sys.exit(f"no such database: {a.db}")
        serve(a.db, a.host, a.port, a.commit)
        return 0
    if a.cmd == "build-db":
        from lantern.kdb import build_db

        if not os.path.exists(a.index):
            sys.exit(f"no such database: {a.index}")
        for d in (a.knowledge, a.math):
            if d and not os.path.isdir(d):
                sys.exit(f"no such directory: {d}")
        build_db(a.index, a.knowledge, a.out, math_dir=a.math, pdf=a.pdf, commit=a.commit,
                 log=lambda m: print(m, flush=True), config=a.config)
        return 0
    if a.cmd == "build":
        from lantern.build import build

        if not os.path.exists(a.db):
            sys.exit(f"no such database: {a.db}")
        from lantern.export import ExportError

        if a.snapshot and a.snapshot_worktree:
            sys.exit("lantern build: --snapshot and --snapshot-worktree both ask for the files; give one")
        kinds = [k for k, on in (("files", a.snapshot or a.snapshot_worktree), ("history", a.snapshot_git),
                                 ("database", a.embed_db)) if on]
        try:
            build(a.db, a.out, cache_dir=a.cache, dot=a.dot, texbin=a.texbin, log=lambda m: print(m, flush=True),
                  exports=kinds, repo=a.repo, max_mb=a.snapshot_max_mb, worktree=a.snapshot_worktree, keep_root=a.keep_root)
        except ExportError as e:
            sys.exit(f"lantern build: {e}")
        return 0
    if a.cmd == "extract":
        from lantern.export import ExportError, extract

        try:
            extract(a.page, a.outdir, log=lambda m: print(m, flush=True), force=a.force)
        except ExportError as e:
            sys.exit(f"lantern extract: {e}")
        return 0
    if a.cmd == "reanchor":
        from lantern.reanchor import reanchor

        rep = reanchor(a.knowledge, a.repo, index=a.index, revs=a.rev, write=not a.dry_run,
                       log=lambda m: print(m, flush=True))
        return 0 if not rep["failed"] else 2
    if a.cmd == "stamp":
        from lantern.reanchor import stamp

        stamp(a.knowledge, a.repo, a.index, write=not a.dry_run, log=lambda m: print(m, flush=True))
        return 0
    if a.cmd == "check":
        from lantern.check import check

        errors = check(a.knowledge, a.index, a.repo, a.math, log=lambda m: print(m, flush=True), config=a.config)
        return 1 if errors else 0
    if a.cmd == "fill-regions":
        from lantern.fill import run as fill_run

        fill_run(a.knowledge, a.index, a.repo, write=not a.dry_run, log=lambda m: print(m, flush=True), config=a.config)
        return 0
    if a.cmd == "info":
        from lantern.index import connect

        db = connect(a.db)
        for c in db.execute("SELECT c.id, p.name, c.hash, c.dirty, c.indexed_at, c.indexer FROM commits c "
                            "JOIN projects p ON p.id=c.project_id ORDER BY c.id"):
            print(f"{c['name']} {c['hash'][:12]}{' (dirty)' if c['dirty'] else ''} indexed {c['indexed_at']} by {c['indexer']}")
            for t in ("modules", "files", "symbols", "occurrences", "relationships", "facts"):
                # a knowledge database keeps its own facts table, with no commit_id: count it whole
                cols = {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
                if not cols:
                    continue
                n = db.execute(f"SELECT COUNT(*) FROM {t}" + (" WHERE commit_id=?" if "commit_id" in cols else ""),
                               (c["id"],) if "commit_id" in cols else ()).fetchone()[0]
                print(f"  {t:14s}{n}")
            for r in db.execute("SELECT kind, COUNT(*) n FROM relationships WHERE commit_id=? GROUP BY kind",
                                (c["id"],)):
                print(f"    {r['kind']:12s}{r['n']}")
        return 0
    return 1
