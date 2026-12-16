# AGENTS.md

Instructions and standing invariants for AI coding agents working on the Lantern repository.

## Overview

Lantern is a zero-dependency Python 3.11+ codebase exploration, knowledge-generation, and auditing tool. It indexes repositories into SQLite (`index.sqlite`), prepares structural evidence (`pkg/`), generates or loads layered knowledge (`docs/lantern/` or `.lantern/knowledge/`), merges everything into `lantern.sqlite`, and compiles an offline interactive HTML viewer (`.lantern/site/` or `.lantern/lantern.html`) plus a read-only MCP server (`lantern mcp`) and local assistant bridge (`lantern assist`).

Start by reading:
- `README.md` for user-facing commands, supported languages, and features.
- `docs/architecture.md` for the 6-stage pipeline, schemas, and security boundaries.
- `docs/implementation.md` for the module map, IR, language backends, plugins, and extension points.
- `docs/cli-and-config.md` for CLI flags and `lantern.toml` options.
- `docs/agents.md` for MCP, headless JSON workflows, and assistant harness protocols.

## Standing Rules

1. **Keep Lantern strictly generic.** Never hardcode a specific repository name, private path, namespace, folder layout, macro, equation, or custom library list into Lantern's code to fix a single project. Anything project-specific belongs in `lantern.toml` (`[conventions]`, `[math]`, `[modules]`, `[paths]`, `[plugin]`, `[prepare]`, `[generate]`) with sensible defaults that work for any repository. Common ecosystem tools and libraries (for example MPI, PETSc, Catch2, pytest) may appear in extendable defaults when they help all projects using them. Check your diff before committing to ensure no project-specific names or local filesystem paths leaked in.
2. **Zero runtime third-party Python dependencies.** `pyproject.toml` declares `dependencies = []`. All Python code in `lantern/` must run on the Python 3.11+ standard library alone. Optional external binaries (Graphviz `dot`, `libclang`, `scip-clang`, `latex`, `dvisvgm`, local agent CLIs) must be detected cleanly and degrade gracefully when missing.
3. **Evidence first, agent verifies.** Every heuristic or judgment emitted by preparation, checking, or analysis scripts (hubs, mass commits, staleness, unresolved citations, skipped comments, layer breaks) must state its rule and include traceable `file:line` or target IDs so a human or agent can verify it directly. Never emit opaque yes/no flags or untraceable counts.
4. **Strict separation of code and project knowledge.** The viewer reads only the compiled knowledge database / chunk payloads. Project-specific curated knowledge (`concepts.json`, `layers.json`, `files/*.json`, `tours.json`) lives in the target repository's `docs/lantern/` (or `.lantern/knowledge/`), never inside Lantern itself.
5. **Security and privacy invariants.**
   - Never persist API keys to disk; config stores only environment variable names (`api_key_env`).
   - Keep `lantern assist` bound to `127.0.0.1` with Host header validation, CORS checks, pairing codes, and bearer tokens.
   - Keep `lantern mcp` strictly read-only.
   - Strip local checkout root paths from built HTML outputs unless `--keep-root` is explicitly passed.
   - Preserve secret redaction in `lantern/backends/config_backend.py` and `lantern/build.py`.
6. **Documentation and UI style.** Plain, precise language in UI text and documentation. No em dashes (U+2014), no filler, no loose analogies.
7. **Verify UI changes visually and mechanically.** Run `node tests/viewer_smoke.js` (and inspect screenshots when changing layout/CSS/SVG rendering) before finishing viewer work.

## Key Implementation Files

- CLI & orchestration: `lantern/cli.py`, `lantern/workspace.py`, `lantern/config.py`, `lantern/llm_config.py`
- IR & indexing: `lantern/model.py`, `lantern/kinds.py`, `lantern/index.py`, `lantern/schema.sql`, `lantern/backends/*`
- Structural prep & checks: `lantern/prepare/*`
- Knowledge generation: `lantern/generate/*`, `lantern/knowledge.py`, `lantern/check.py`, `lantern/citations.py`, `lantern/fill.py`, `lantern/reanchor.py`
- Merged DB, diff, trace, reviews: `lantern/kdb.py`, `lantern/knowledge_schema.sql`, `lantern/diff.py`, `lantern/trace.py`, `lantern/reviews.py`, `lantern/readability.py`
- Offline viewer build & assets: `lantern/build.py`, `lantern/export.py`, `lantern/viewer/*`
- AI assistant bridge & MCP: `lantern/assist/*`, `lantern/mcp.py`

## Verification Commands

```bash
# Full Python test suite (also runs viewer_smoke.js when node is installed)
python3 -m unittest

# Run a single test module
python3 -m unittest tests.test_cli_overhaul -v

# Run viewer smoke test directly on a built site
node tests/viewer_smoke.js .lantern/site/index.html

# Verify package metadata and clean build
python3 -m lantern --version
python3 -m lantern doctor --offline --json
```
