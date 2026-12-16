# CLAUDE.md

Guidance for Claude Code and other coding agents working in this repository.

See [AGENTS.md](AGENTS.md) for the complete set of standing rules, architectural invariants, key module locations, and verification commands.

Quick summary:
- Keep Lantern strictly generic (no project-specific names or local paths in code or docs) and zero-dependency on Python 3.11+ stdlib.
- Preserve plain, precise prose with no em dashes (U+2014) in UI strings and documentation.
- Read `README.md`, `docs/architecture.md`, and `docs/implementation.md` before modifying pipeline stages, schemas, backends, or viewer bundles.
- Run `python3 -m unittest` from the repository root before completing changes, and verify UI changes with `node tests/viewer_smoke.js` and visual inspection when applicable.
