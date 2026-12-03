"""Command line: lantern index | build | serve | info."""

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

    p = sub.add_parser("serve", help="serve the web page for an index")
    p.add_argument("--db", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--commit", help="commit hash prefix to show (default: the latest indexed)")

    p = sub.add_parser("build", help="write one self-contained HTML file to open in a browser")
    p.add_argument("--db", required=True)
    p.add_argument("--content", required=True, help="content.json: conceptual layers and plain explanations")
    p.add_argument("--math", help="directory with the LaTeX notes (.tex, macros.tex, anchors.tsv, the .aux of the PDF)")
    p.add_argument("--pdf", help="the notes PDF to link to (default: <math>/implemented_math.pdf when present)")
    p.add_argument("--out", required=True, help="HTML file to write")
    p.add_argument("--commit", help="commit hash prefix to show (default: the latest indexed)")
    p.add_argument("--cache", help="cache directory for rendered equations (default: .lantern-cache/math next to --out)")
    p.add_argument("--dot", help="Graphviz dot binary (default: dot on PATH, then /opt/homebrew/bin/dot)")
    p.add_argument("--texbin", default="/Library/TeX/texbin", help="directory searched first for latex and dvisvgm")

    p = sub.add_parser("info", help="print counts for an index")
    p.add_argument("--db", required=True)

    a = ap.parse_args(argv)
    if a.cmd == "index":
        from lantern.index import run_index

        overrides = {k: v for k, v in (("jobs", a.jobs), ("indexer", a.indexer)) if v}
        run_index(a.repo, a.compdb, a.db, a.config, log=lambda m: print(m, flush=True), overrides=overrides)
        return 0
    if a.cmd == "serve":
        from lantern.server import serve

        if not os.path.exists(a.db):
            sys.exit(f"no such database: {a.db}")
        serve(a.db, a.host, a.port, a.commit)
        return 0
    if a.cmd == "build":
        from lantern.build import build

        for path, what in ((a.db, "database"), (a.content, "content file")):
            if not os.path.exists(path):
                sys.exit(f"no such {what}: {path}")
        if a.math and not os.path.isdir(a.math):
            sys.exit(f"no such directory: {a.math}")
        build(a.db, a.content, a.out, math_dir=a.math, pdf=a.pdf, commit=a.commit, cache_dir=a.cache,
              dot=a.dot, texbin=a.texbin, log=lambda m: print(m, flush=True))
        return 0
    if a.cmd == "info":
        from lantern.index import connect

        db = connect(a.db)
        for c in db.execute("SELECT c.id, p.name, c.hash, c.dirty, c.indexed_at, c.indexer FROM commits c "
                            "JOIN projects p ON p.id=c.project_id ORDER BY c.id"):
            print(f"{c['name']} {c['hash'][:12]}{' (dirty)' if c['dirty'] else ''} indexed {c['indexed_at']} by {c['indexer']}")
            for t in ("modules", "files", "symbols", "occurrences", "relationships", "facts"):
                n = db.execute(f"SELECT COUNT(*) FROM {t} WHERE commit_id=?", (c["id"],)).fetchone()[0]
                print(f"  {t:14s}{n}")
            for r in db.execute("SELECT kind, COUNT(*) n FROM relationships WHERE commit_id=? GROUP BY kind",
                                (c["id"],)):
                print(f"    {r['kind']:12s}{r['n']}")
        return 0
    return 1
