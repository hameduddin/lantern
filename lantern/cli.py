"""Command line: lantern index | prepare | packs | checks | generate | plain | build-db | build | reanchor | stamp | check | fill-regions | serve | assist | info."""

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

    p = sub.add_parser("generate", help="deterministically generate knowledge files at a chosen exploration level (0..4)")
    p.add_argument("package", help="package directory from lantern prepare")
    p.add_argument("--knowledge", required=True, help="knowledge directory to write (<repo>/docs/lantern)")
    p.add_argument("--repo", help="repository root (default: recorded in package MANIFEST.json)")
    p.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=1,
                   help="exploration depth: 0 baseline (no LLM), 1 map, 2 files, 3 files+symbols, 4 regions (default 1)")
    p.add_argument("--only", help="scope selector: all, core, stale, top:N%%, top:N, concept:<id>, layer:<id>, or globs")
    p.add_argument("--backend",
                   choices=["none", "claude-cli", "agy-cli", "anthropic-api", "openai", "deepseek", "gemini", "gemini-api", "openai-compat", "cmd"],
                   default="claude-cli", help="stateless LLM backend (default claude-cli)")
    p.add_argument("--model-high", help="model name for Level 1 architecture queries")
    p.add_argument("--model-fast", help="model name for Levels 2-4 batch queries and audits")
    p.add_argument("--backend-cmd", dest="backend_cmd",
                   help="shell command for --backend cmd (JSON on stdin -> JSON on stdout)")
    p.add_argument("--base-url", help="base URL for --backend openai-compat (e.g. local Ollama/vLLM)")
    p.add_argument("--cache", help="cache directory for LLM query responses (default: .lantern-cache/llm next to --knowledge)")
    p.add_argument("--skip-documented", action="store_true",
                   help="skip public symbols that already have a doc comment in source (keeps Level 0 extracted note)")
    p.add_argument("--audit", type=int, default=0, help="after generation, audit up to N notes against source (default 0)")
    p.add_argument("--workers", type=int, default=1, help="parallel workers for Level 2-4 batch queries (default 1)")
    p.add_argument("--batch-tokens", type=int, default=None, help="target input tokens per batch query (default 14000)")
    p.add_argument("--batch-files", type=int, default=None, help="max files per batch query (default 8)")
    p.add_argument("--map-reduce-threshold", type=int, default=None,
                   help="use 2-step hierarchical Level 1 when indexed files exceed this count (default 250)")
    p.add_argument("--small-file-lines", type=int, default=None,
                   help="files with <= N code lines use full text in descriptors (default 80)")
    p.add_argument("--doc-symbol-ratio", type=float, default=None,
                   help="documented symbol fraction to treat a file as well-documented (default 0.5)")
    p.add_argument("--doc-comment-ratio", type=float, default=None,
                   help="comment-to-code ratio to treat a file as well-documented (default 0.20)")
    p.add_argument("--sample-base-lines", type=int, default=None,
                   help="opaque-file sampling base lines before sqrt scaling (default 30)")
    p.add_argument("--sample-sqrt-coeff", type=float, default=None,
                   help="opaque-file sampling sqrt(lines) coefficient (default 3.0)")
    p.add_argument("--sample-max-lines", type=int, default=None,
                   help="opaque-file sampling hard line ceiling (default 140)")
    p.add_argument("--sample-strata", type=int, default=None,
                   help="opaque-file interior positional bands to sample (default 3)")
    p.add_argument("--no-descriptors", action="store_true",
                   help="skip the Level 1 file-descriptor summarizer stage and classify directly from metadata")
    p.add_argument("--summarizer-backend",
                   choices=["claude-cli", "agy-cli", "anthropic-api", "openai", "deepseek", "gemini", "gemini-api", "openai-compat", "cmd"],
                   help="optional separate backend for file descriptors (e.g. agy-cli, deepseek, gemini, openai, openai-compat)")
    p.add_argument("--summarizer-model", help="model name for the file-descriptor summarizer backend")
    p.add_argument("--summarizer-base-url", help="base URL for --summarizer-backend openai-compat")
    p.add_argument("--summarizer-api-key-env", help="env var holding the API key for an OpenAI-compatible summarizer")
    p.add_argument("--summarizer-cmd", help="shell command for --summarizer-backend cmd")
    p.add_argument("--doc-verify-lines", type=int, help="code verification lines appended to documented-file packets")
    p.add_argument("--reduce-max-cards", type=int, help="max cards for flat-leaf reduce (default 80)")
    p.add_argument("--reduce-batch-cards", type=int, help="max cards per Pass 2 classification batch (default 35)")
    p.add_argument("--reduce-batch-tokens", type=int, help="token budget per Pass 2 classification batch (default 10000)")
    p.add_argument("--skeleton-max-tokens", type=int, help="input token budget for Pass 1 global skeleton (default 16000)")
    p.add_argument("--llm-timeout", type=int, help="per-call LLM timeout in seconds (default 240)")
    p.add_argument("--llm-max-tokens", type=int, help="max output tokens for API/OpenAI-compat backends (default 8192)")
    p.add_argument("--llm-context-tokens", type=int, help="auto-scale batch token budgets for small-context local models (e.g. 8192)")
    p.add_argument("--update", action="store_true",
                   help="incremental update: re-anchor shifted regions, prune deleted files, place new files, and regenerate only stale items")
    p.add_argument("--plain", action="store_true",
                   help="run a plain-English LLM rewrite pass over generated knowledge prose")
    p.add_argument("--dry-run", action="store_true", help="print the exact query plan and exit without calling any LLM")
    p.add_argument("--json", action="store_true", help="with --dry-run, print the query plan as JSON")
    p.add_argument("--config", help="lantern.toml (default: the repository's, else the knowledge directory's)")

    p = sub.add_parser("plain", help="rewrite knowledge prose in plain English using an LLM")
    p.add_argument("knowledge", help="knowledge directory to rewrite in plain English")
    p.add_argument("--backend",
                   choices=["none", "claude-cli", "agy-cli", "anthropic-api", "openai", "deepseek",
                            "gemini", "gemini-api", "openai-compat", "cmd"],
                   default="claude-cli", help="stateless LLM backend (default claude-cli)")
    p.add_argument("--model", help="model name for the plain-English pass (defaults to backend's fast model)")
    p.add_argument("--backend-cmd", dest="backend_cmd",
                   help="shell command for --backend cmd (JSON on stdin -> JSON on stdout)")
    p.add_argument("--base-url", help="base URL for --backend openai-compat (e.g. local Ollama/vLLM)")
    p.add_argument("--cache", help="cache directory for LLM query responses")
    p.add_argument("--workers", type=int, default=4, help="parallel workers for batch queries (default 4)")
    p.add_argument("--only", help="optional category or file-glob filter (e.g. files,symbols or src/**)")
    p.add_argument("--batch-tokens", type=int, default=8000, help="target input tokens per batch query (default 8000)")
    p.add_argument("--llm-timeout", type=int, default=240, help="per-call LLM timeout in seconds (default 240)")
    p.add_argument("--dry-run", action="store_true", help="print the rewrite plan and exit without calling any LLM")
    p.add_argument("--json", action="store_true", help="with --dry-run, print the rewrite summary as JSON")
    p.add_argument("--config", help="lantern.toml (default: the repository's, else the knowledge directory's)")

    p = sub.add_parser("serve", help="serve the web page for an index")
    p.add_argument("--db", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--commit", help="commit hash prefix to show (default: the latest indexed)")

    p = sub.add_parser("assist", help="run the local Live Assistant bridge for an interactive Lantern viewer")
    p.add_argument("--db", required=True, help="knowledge or index SQLite database")
    p.add_argument("--serve", help="HTML file or chunked build directory to serve at http://127.0.0.1:<port>/ with auto-paired token URL")
    p.add_argument("--knowledge", help="knowledge directory to enable saving approved notes back to knowledge/")
    p.add_argument("--repo", help="repository root")
    p.add_argument("--harness", choices=["auto", "acp", "claude", "opencode"], default="auto",
                   help="local assistant harness (default auto)")
    p.add_argument("--agent", help="explicit ACP agent command string, e.g. 'gemini --acp' or 'codex --acp'")
    p.add_argument("--model", help="optional model override")
    p.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8766, help="bind port (default 8766)")
    p.add_argument("--open", action="store_true", help="open the paired URL in the default browser")

    p = sub.add_parser("build-db", help="index database + knowledge files + math notes -> knowledge database")
    p.add_argument("--index", required=True, help="index database (lantern index)")
    p.add_argument("--knowledge", required=True, help="knowledge directory (<repo>/docs/lantern)")
    p.add_argument("--math", help="directory with the LaTeX notes (.tex, macros.tex, anchors.tsv, the .aux of the PDF)")
    p.add_argument("--pdf", help="the notes PDF to link to (default: [math] pdf of lantern.toml, relative to --math)")
    p.add_argument("--out", required=True, help="knowledge database to write")
    p.add_argument("--commit", help="commit hash prefix to take from the index (default: the latest indexed)")
    p.add_argument("--config", help="lantern.toml (default: the repository's, else the knowledge directory's)")
    p.add_argument("--reviews", help="optional reviews JSON or prior .lantern.sqlite to carry review_notes forward")

    p = sub.add_parser("build", help="write one self-contained HTML file (--out) or chunked folder (--dir) from a knowledge database")
    p.add_argument("--db", required=True, help="knowledge database (lantern build-db)")
    p.add_argument("--out", help="single self-contained HTML file to write")
    p.add_argument("--dir", dest="out_dir", help="output directory for a chunked offline build (index.html + data/*.js)")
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
    p.add_argument("--no-exports", action="store_true", help="skip default sidecar database/files exports on --dir builds")
    p.add_argument("--snapshot-max-mb", type=float, default=50, help="largest the embedded exports may be together (default 50)")
    p.add_argument("--keep-root", action="store_true",
                   help="keep the absolute path of the indexed checkout in the page (links to the working copy; for local use)")
    p.add_argument("--repo", help="repository for --snapshot and --snapshot-git (default: the root recorded in the database)")

    p = sub.add_parser("extract", help="write out the exports embedded in a page and check them against their manifests")
    p.add_argument("page", help="HTML page from lantern build")
    p.add_argument("outdir", help="directory to write to")
    p.add_argument("--force", action="store_true", help="write into a directory that is not empty (files of the same name are replaced)")

    p = sub.add_parser("reviews", help="export or import reader review notes and flags on a knowledge database")
    p.add_argument("action", choices=["export", "import"], help="export to JSON or import/merge from JSON or another DB")
    p.add_argument("--db", required=True, help="knowledge database (.lantern.sqlite)")
    p.add_argument("--file", required=True, help="reviews JSON file (or source .sqlite for import)")
    p.add_argument("--include-deleted", action="store_true", help="include deleted tombstones when exporting")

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

    p = sub.add_parser("fill-regions", help="give every uncovered line of every indexed source file an auto region")
    p.add_argument("--knowledge", required=True)
    p.add_argument("--index", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--dry-run", action="store_true", help="measure only; write nothing")
    p.add_argument("--config", help="lantern.toml (default: the repository's, else the knowledge directory's)")

    p = sub.add_parser("info", help="print counts for an index")
    p.add_argument("--db", required=True)

    p = sub.add_parser("run", help="one-command pipeline: index -> prepare -> generate -> fill-regions -> build-db -> build")
    p.add_argument("repo", help="repository root")
    p.add_argument("--out", help="single self-contained HTML file to write")
    p.add_argument("--dir", dest="out_dir", help="output directory for a chunked offline build (index.html + data/*.js)")
    p.add_argument("--knowledge", help="knowledge directory (default: <work>/knowledge)")
    p.add_argument("--work", help="working directory for index, prepare package, and knowledge DB (default: .lantern-work next to --out/--dir)")
    p.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=1, help="generation depth 0..4 (default 1)")
    p.add_argument("--only", help="scope selector for Levels 2-4 (e.g. top:10%%, core, stale, globs)")
    p.add_argument("--update", action="store_true", help="incremental update: re-anchor and regenerate only stale items")
    p.add_argument("--backend", default="claude-cli",
                   choices=["none", "claude-cli", "agy-cli", "anthropic-api", "openai", "deepseek",
                            "gemini", "gemini-api", "openai-compat", "cmd"],
                   help="LLM backend for Levels 1-4 (default claude-cli)")
    p.add_argument("--model-high", help="model name for Level 1 architecture queries")
    p.add_argument("--model-fast", help="model name for Levels 2-4 batch queries")
    p.add_argument("--backend-cmd", help="shell command for --backend cmd")
    p.add_argument("--base-url", help="base URL for --backend openai-compat")
    p.add_argument("--workers", type=int, default=4, help="parallel workers for batch queries (default 4)")
    p.add_argument("--skip-documented", action="store_true", help="skip symbols that already have a doc comment in source")
    p.add_argument("--plain", action="store_true",
                   help="run a plain-English LLM rewrite pass over knowledge and region prose before building the viewer")
    p.add_argument("--no-fill", action="store_true", help="skip deterministic fill-regions step")
    p.add_argument("--embed-db", action="store_true", help="embed the knowledge database in the Export menu")
    p.add_argument("--snapshot", action="store_true", help="embed the indexed source files at HEAD in the Export menu")
    p.add_argument("--snapshot-worktree", action="store_true", help="embed the working tree files (works on non-git folders too)")
    p.add_argument("--no-exports", action="store_true", help="skip default sidecar database/files exports on --dir builds")
    p.add_argument("--snapshot-max-mb", type=float, default=50, help="export size cap in MB (default 50)")
    p.add_argument("--math", help="optional LaTeX math notes directory")
    p.add_argument("--compdb", help="compile_commands.json (for C/C++ repos)")
    p.add_argument("--config", help="lantern.toml path")
    p.add_argument("--jobs", type=int, help="parallel indexing workers")
    p.add_argument("--dot", help="Graphviz dot binary")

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
    if a.cmd == "generate":
        import json

        from lantern.generate.driver import run_generation
        from lantern.generate.llm import LLMError

        if not os.path.isdir(a.package) or not os.path.isfile(os.path.join(a.package, "MANIFEST.json")):
            sys.exit(f"lantern generate: {a.package!r} is not a lantern prepare package")
        if a.plain and a.backend == "none":
            sys.exit("lantern generate: --plain requires an LLM backend (pass --backend other than none)")
        repo = a.repo
        if not repo:
            with open(os.path.join(a.package, "MANIFEST.json"), encoding="utf-8") as f:
                rm = json.load(f).get("repo") or {}
                repo = rm.get("path") or rm.get("root")
        if not repo or not os.path.isdir(repo):
            sys.exit("lantern generate: could not determine repository root (pass --repo)")
        gen_overrides = {
            "batch_tokens": a.batch_tokens,
            "batch_files": a.batch_files,
            "map_reduce_threshold": a.map_reduce_threshold,
            "small_file_lines": a.small_file_lines,
            "doc_symbol_ratio": a.doc_symbol_ratio,
            "doc_comment_ratio": a.doc_comment_ratio,
            "sample_base_lines": a.sample_base_lines,
            "sample_sqrt_coeff": a.sample_sqrt_coeff,
            "sample_max_lines": a.sample_max_lines,
            "sample_strata": a.sample_strata,
            "use_descriptors": False if a.no_descriptors else None,
            "summarizer_backend": a.summarizer_backend,
            "summarizer_model": a.summarizer_model,
            "summarizer_base_url": a.summarizer_base_url,
            "summarizer_api_key_env": a.summarizer_api_key_env,
            "summarizer_cmd": a.summarizer_cmd,
            "doc_verify_lines": a.doc_verify_lines,
            "reduce_max_cards": a.reduce_max_cards,
            "reduce_batch_cards": a.reduce_batch_cards,
            "reduce_batch_tokens": a.reduce_batch_tokens,
            "skeleton_max_tokens": a.skeleton_max_tokens,
            "llm_timeout": a.llm_timeout,
            "llm_max_tokens": a.llm_max_tokens,
            "llm_context_tokens": a.llm_context_tokens,
        }
        log = (lambda _: None) if (a.dry_run and a.json) else (lambda m: print(m, flush=True))
        try:
            res = run_generation(
                a.package, a.knowledge, repo, level=a.level, only=a.only,
                backend_name="none" if a.level == 0 else a.backend,
                model_high=a.model_high, model_fast=a.model_fast,
                cmd=a.backend_cmd, base_url=a.base_url, cache_dir=a.cache,
                skip_documented=a.skip_documented, audit_n=a.audit,
                workers=a.workers, settings_overrides=gen_overrides,
                dry_run=a.dry_run, config=a.config, update=a.update,
                log=log,
            )
            if a.plain:
                from lantern.generate.plain import run_plain

                plain_res = run_plain(
                    a.knowledge,
                    backend_name=a.backend,
                    model=a.model_fast,
                    cmd=a.backend_cmd,
                    base_url=a.base_url,
                    cache_dir=a.cache,
                    workers=a.workers,
                    dry_run=a.dry_run,
                    timeout=a.llm_timeout or 240,
                    config=a.config,
                    log=log,
                )
                if a.dry_run and a.json:
                    res["plain"] = plain_res
        except (LLMError, ValueError) as e:
            sys.exit(f"lantern generate: {e}")
        if a.dry_run and a.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    if a.cmd == "plain":
        if not os.path.isdir(a.knowledge):
            sys.exit(f"lantern plain: no such directory: {a.knowledge}")
        import json

        from lantern.generate.llm import LLMError
        from lantern.generate.plain import run_plain
        log = (lambda _: None) if (a.dry_run and a.json) else (lambda m: print(m, flush=True))
        try:
            res = run_plain(
                a.knowledge,
                backend_name=a.backend,
                model=a.model,
                cmd=a.backend_cmd,
                base_url=a.base_url,
                cache_dir=a.cache,
                workers=a.workers,
                only=a.only,
                dry_run=a.dry_run,
                batch_tokens=a.batch_tokens,
                timeout=a.llm_timeout,
                config=a.config,
                log=log,
            )
        except (LLMError, ValueError) as e:
            sys.exit(f"lantern plain: {e}")
        if a.dry_run and a.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    if a.cmd == "serve":
        from lantern.server import serve

        if not os.path.exists(a.db):
            sys.exit(f"no such database: {a.db}")
        serve(a.db, a.host, a.port, a.commit)
        return 0
    if a.cmd == "assist":
        import shlex

        from lantern.assist.server import run_assist_server

        if not os.path.exists(a.db):
            sys.exit(f"no such database: {a.db}")
        if a.serve and not os.path.exists(a.serve):
            sys.exit(f"no such file or directory: {a.serve}")
        if a.knowledge and not os.path.isdir(a.knowledge):
            sys.exit(f"no such directory: {a.knowledge}")
        if a.repo and not os.path.isdir(a.repo):
            sys.exit(f"no such directory: {a.repo}")
        agent_cmd = shlex.split(a.agent) if a.agent else None
        run_assist_server(
            a.db,
            serve_path=a.serve,
            knowledge_dir=a.knowledge,
            repo=a.repo,
            harness_kind=a.harness,
            agent_cmd=agent_cmd,
            model=a.model,
            host=a.host,
            port=a.port,
            open_browser=a.open,
            log=lambda m: print(m, flush=True),
        )
        return 0
    if a.cmd == "build-db":
        from lantern.kdb import build_db

        if not os.path.exists(a.index):
            sys.exit(f"no such database: {a.index}")
        for d in (a.knowledge, a.math):
            if d and not os.path.isdir(d):
                sys.exit(f"no such directory: {d}")
        build_db(a.index, a.knowledge, a.out, math_dir=a.math, pdf=a.pdf, commit=a.commit,
                 log=lambda m: print(m, flush=True), config=a.config, reviews_path=a.reviews)
        return 0
    if a.cmd == "reviews":
        import json
        import sqlite3
        from lantern import reviews as REV

        if not os.path.exists(a.db):
            sys.exit(f"no such database: {a.db}")
        if a.action == "export":
            conn = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
            try:
                payload = REV.export_reviews_payload(conn, include_deleted=a.include_deleted)
            finally:
                conn.close()
            with open(a.file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            print(f"exported {len(payload['reviews'])} review notes to {a.file}", flush=True)
            return 0
        incoming = REV.load_reviews_source(a.file)
        conn = sqlite3.connect(a.db)
        try:
            res = REV.merge_reviews(conn, incoming)
            conn.commit()
        finally:
            conn.close()
        print(
            f"merged reviews into {a.db}: {res['inserted']} inserted, {res['updated']} updated, {res['skipped']} skipped",
            flush=True,
        )
        return 0
    if a.cmd == "build":
        from lantern.build import build, build_dir

        if not os.path.exists(a.db):
            sys.exit(f"no such database: {a.db}")
        if bool(a.out) == bool(a.out_dir):
            sys.exit("lantern build: give exactly one of --out <page.html> or --dir <outdir>")
        from lantern.export import ExportError

        if a.snapshot and a.snapshot_worktree:
            sys.exit("lantern build: --snapshot and --snapshot-worktree both ask for the files; give one")
        kinds = [k for k, on in (("files", a.snapshot or a.snapshot_worktree), ("history", a.snapshot_git),
                                 ("database", a.embed_db)) if on]
        try:
            if a.out_dir:
                dir_exports = () if a.no_exports else (kinds if kinds else None)
                build_dir(a.db, a.out_dir, cache_dir=a.cache, dot=a.dot, texbin=a.texbin,
                          log=lambda m: print(m, flush=True), exports=dir_exports, repo=a.repo,
                          max_mb=a.snapshot_max_mb, worktree=a.snapshot_worktree, keep_root=a.keep_root)
            else:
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
    if a.cmd == "run":
        from lantern.build import build, build_dir
        from lantern.export import ExportError
        from lantern.fill import run as fill_run
        from lantern.generate.driver import run_generation
        from lantern.generate.llm import LLMError
        from lantern.index import run_index
        from lantern.kdb import build_db
        from lantern.prepare import prepare

        if not os.path.isdir(a.repo):
            sys.exit(f"no such directory: {a.repo}")
        if bool(a.out) == bool(a.out_dir):
            sys.exit("lantern run: give exactly one of --out <page.html> or --dir <outdir>")
        if a.plain and a.backend == "none":
            sys.exit("lantern run: --plain requires an LLM backend (pass --backend other than none)")
        work = os.path.abspath(a.work or os.path.join(os.path.dirname(os.path.abspath(a.out or a.out_dir)), ".lantern-work"))
        os.makedirs(work, exist_ok=True)
        idx_db = os.path.join(work, "index.sqlite")
        pkg_dir = os.path.join(work, "pkg")
        kdir = os.path.abspath(a.knowledge or os.path.join(work, "knowledge"))
        kdb_path = os.path.join(work, "lantern.sqlite")
        cache_dir = os.path.join(work, "llm-cache")
        log = lambda m: print(m, flush=True)

        overrides = {}
        if a.jobs is not None:
            overrides["jobs"] = a.jobs
        log("==> [1/6] index")
        run_index(a.repo, compdb=a.compdb, db_path=idx_db, config_path=a.config, log=log, overrides=overrides)
        log("==> [2/6] prepare")
        prepare(a.repo, pkg_dir, config_path=a.config, index=idx_db, log=log)
        log(f"==> [3/6] generate (level {a.level}{', --update' if a.update else ''})")
        try:
            run_generation(
                pkg_dir, kdir, a.repo, level=a.level, only=a.only,
                backend_name="none" if a.level == 0 else a.backend,
                model_high=a.model_high, model_fast=a.model_fast,
                cmd=a.backend_cmd, base_url=a.base_url,
                cache_dir=cache_dir, skip_documented=a.skip_documented,
                workers=a.workers, config=a.config, update=a.update, log=log,
            )
        except (LLMError, ValueError) as e:
            sys.exit(f"lantern run: {e}")
        if not a.no_fill:
            log("==> [4/6] fill-regions")
            fill_run(kdir, idx_db, a.repo, write=True, log=log, config=a.config)
        if a.plain:
            from lantern.generate.plain import run_plain

            log("==> [4b/6] plain-english pass")
            try:
                run_plain(
                    kdir,
                    backend_name=a.backend,
                    model=a.model_fast,
                    cmd=a.backend_cmd,
                    base_url=a.base_url,
                    cache_dir=cache_dir,
                    workers=a.workers,
                    config=a.config,
                    log=log,
                )
            except (LLMError, ValueError) as e:
                sys.exit(f"lantern run: {e}")
        log("==> [5/6] build-db")
        build_db(idx_db, kdir, kdb_path, math_dir=a.math, log=log, config=a.config)
        log("==> [6/6] build")
        kinds = [k for k, on in (("files", a.snapshot or a.snapshot_worktree), ("database", a.embed_db)) if on]
        try:
            if a.out_dir:
                dir_exports = () if a.no_exports else (kinds if kinds else None)
                build_dir(kdb_path, a.out_dir, dot=a.dot, log=log, exports=dir_exports, repo=a.repo,
                          max_mb=a.snapshot_max_mb, worktree=a.snapshot_worktree)
            else:
                build(kdb_path, a.out, dot=a.dot, log=log, exports=kinds, repo=a.repo,
                      max_mb=a.snapshot_max_mb, worktree=a.snapshot_worktree)
        except ExportError as e:
            sys.exit(f"lantern run: {e}")
        return 0
    return 1
