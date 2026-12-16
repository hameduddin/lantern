# Contributing to Lantern

Thank you for your interest in contributing to Lantern.

## Development Setup

Lantern requires Python 3.11+ and has zero runtime third-party Python dependencies.

```bash
git clone https://github.com/hameduddin/lantern.git
cd lantern
pip install -e .
lantern doctor
```

Optional tools for full test coverage:
- Graphviz (`dot`) for SVG diagram tests
- Node.js (`node`) for `tests/viewer_smoke.js`
- LLVM / `libclang` for C/C++ indexing tests
- TeX (`latex` + `dvisvgm`) for LaTeX math rendering tests

## Running Tests

```bash
# Run the full Python test suite
python3 -m unittest

# Run a targeted test module
python3 -m unittest tests.test_cli_overhaul -v

# Run the standalone Node.js viewer smoke test
node tests/viewer_smoke.js .lantern/site/index.html
```

## Design Rules

1. **Zero runtime third-party Python dependencies**: everything under `lantern/` must run on the Python 3.11+ standard library.
2. **Keep Lantern generic**: never hardcode project-specific repository names, paths, macros, or bespoke rules into Lantern. Put project-specific settings in `lantern.toml` or `[plugin]`.
3. **Traceable evidence**: analysis heuristics and checks should always expose their rule and backing `file:line` or target IDs.
4. **Plain, precise prose**: keep UI labels and documentation clear and concise, with no em dashes (U+2014).
5. **Security & privacy**: never persist API keys to disk, preserve loopback/auth checks in `lantern assist`, keep `lantern mcp` read-only, and preserve secret redaction in `config_backend.py` and `build.py`.

## Pull Requests

- Keep changes focused and add unit tests in `tests/` covering new behavior or bug fixes.
- If you modify `lantern/viewer/*` or `lantern/build.py`, verify with `node tests/viewer_smoke.js` and visually inspect the rendered viewer in both Panes and Canvas layouts.
- Update relevant guides under `docs/` and `README.md` when adding CLI flags, configuration keys, backends, or viewer features.

## License

By contributing to Lantern, you agree that your contributions will be licensed under the Apache License, Version 2.0 (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).
