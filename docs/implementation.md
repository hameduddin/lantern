# Lantern Implementation & Extension Guide

This guide provides the implementation details needed by contributors and AI coding agents to understand Lantern's internals, add language backends, write project plugins, integrate custom LLM providers, drive Lantern programmatically from Python, or extend the offline viewer.

---

## 1. Module Map (`lantern/`)

### Core CLI, Config & Orchestration
- `lantern/__init__.py`, `lantern/__main__.py`: Package version (`__version__`) and `python -m lantern` entry point.
- `lantern/cli.py`: `argparse` command definitions and dispatch for Tier 1, Tier 2, and Tier 3 commands.
- `lantern/workspace.py`: `.lantern/` workspace resolution, 6-stage `run_pipeline()`, interactive/JSON estimator, `open_viewer()`, `run_doctor()`, config scaffolding.
- `lantern/config.py`: `Config` and `Module` dataclasses, `lantern.toml` parser, `LANGUAGE_EXTENSIONS`, `CODE_LANGUAGES_ORDER`, `DEFAULT_EXCLUDE`, `detect_repo_languages()`.
- `lantern/llm_config.py`: `PROVIDERS` registry (`ProviderSpec`), `--llm` spec parser, user-global `~/.config/lantern/config.toml` loader, environment/localhost prober, precedence resolver.
- `lantern/help_topics.py`: Built-in topic manuals (`llm`, `config`, `levels`, `plumbing`, `all`) and `man(1)` roff generator.
- `lantern/globs.py`: `**`-aware path glob matcher.
- `lantern/kinds.py`: Canonical symbol kind sets (kept in sync with `lantern/viewer/viewer.js`).

### Indexing & Language Backends
- `lantern/model.py`: Language-neutral IR (`SymbolRec`, `OccRec`, `RelRec`, `FactRec`, `IndexData`).
- `lantern/index.py`: Git-aware file collector, backend dispatch/merge, SQLite loader, plugin runner.
- `lantern/schema.sql`: Index SQLite schema.
- `lantern/compdb.py`: `compile_commands.json` loader and compiler-wrapper flag normalization.
- `lantern/plugins.py`: `[plugin]` loader (`Context`, `module_of`, `facts`).
- `lantern/backends/__init__.py`: C/C++ backend selector (`scip-clang` vs `libclang`).
- `lantern/backends/libclang_backend.py`: Multiprocessing C/C++ indexer using `libclang`.
- `lantern/backends/scip_backend.py`: C/C++ indexer using `scip-clang` + stdlib protobuf decoder.
- `lantern/backends/python_backend.py`: Python indexer via stdlib `ast`.
- `lantern/backends/ts_backend.py`: Pure-stdlib TypeScript/JavaScript tokenizer and parser.
- `lantern/backends/rust/`: Pure-stdlib Rust analyzer (`cargo.py` workspace/module resolver, `lexer.py`, `backend.py`, `statements.py`).
- `lantern/backends/go_backend.py`: Pure-stdlib Go lexer/parser and `go.mod` resolver.
- `lantern/backends/java_backend.py`: Pure-stdlib Java lexer/parser and Maven/Gradle resolver.
- `lantern/backends/swift_backend.py`: Pure-stdlib Swift lexer/parser and `Package.swift` resolver.
- `lantern/backends/config_backend.py`: Pure-stdlib TOML, JSON/JSONC, YAML indexer with secret redaction.

### Structural Preparation (`lantern/prepare/`)
- `run.py`, `util.py`: Orchestrates `pkg/` output, `MANIFEST.json`, and `--since` incremental staleness.
- `skeleton.py`: Inventory, declarations, dependency matrices/cycles, entry points, run paths, cross-module types, candidate missing edges, long-function outlines, labelled comments.
- `evidence.py`: Utility hubs, weighted file graph, Louvain clustering, change coupling (excluding mass commits), test co-coverage, PageRank centrality, reachability.
- `documents.py`: Markdown/RST/LaTeX section parser, git-blame dates, code/path mention linking, LaTeX `\label`/`anchors.tsv`/`[IM ...]` tags, decision records.
- `history.py`: Git commit log parser, mass-commit detection, per-file history linkage.
- `testcases.py`: Test case extraction, reached files, reference fixtures.
- `buildinfo.py`: Read-only CMake File API + `CTestTestfile.cmake` + compdb target/test/generated-file mapping.
- `digest.py`, `digest2.py`: Token-capped digests, `stats.json`, `estimate.json`.
- `packs.py`: Budgeted Phase-2 context packs for external agent workflows.
- `checks.py`: Deterministic quality gates (`concepts`, `roundtrip-*`, `coverage`, `crosscheck`, `audit-*`, `questions*`).

### Knowledge Generation (`lantern/generate/`)
- `driver.py`: L0-L4 orchestration, `--only` scoping, batching, schema/domain validation, max-1 repair loop, `plan_generation()`, `plan_all_levels()`, `run_generation()`.
- `baseline.py`: Level 0 zero-LLM deterministic knowledge generator.
- `llm.py`: Stateless `LLMBackend` implementations, `ResponseCache`, `make_backend()`.
- `queries.py`: Stateless `QuerySpec` catalog, prompt/evidence builders, strict JSON schemas.
- `evidence_extract.py`: Four-regime file evidence extractor (`small`, `documented`, `opaque` sublinear stratified sampling, `multi-role`).
- `precompute.py`: SCC layering, concept dossiers, function pre-slicing, glossary candidates, runpath stages, specificity-mass edge budgets.
- `plain.py`: Optional plain-English prose rewrite pass (`lantern plain` / `--plain`).
- `settings.py`: `GENERATE_DEFAULTS`, `[generate]` validation, idempotent `llm_context_tokens` auto-scaling.
- `eval.py`: Clustering evaluation metrics (MoJoFM, Adjusted Rand Index).

### Knowledge Assembly, Analysis & Viewer Build
- `lantern/knowledge.py`: `docs/lantern/` JSON serialization (`split`, `join`, `load`, `write_dir`, provenance helpers).
- `lantern/knowledge_schema.sql`, `lantern/kdb.py`: Merged knowledge DB builder (`lantern build-db`).
- `lantern/fill.py`: Deterministic `fill-regions` coverage from indexed `statements`.
- `lantern/reanchor.py`: Region line-shift re-anchoring (`reanchor`) and SHA-256 stamping (`stamp`).
- `lantern/check.py`, `lantern/citations.py`: Knowledge integrity checker and canonical `[[...]]` citation resolver.
- `lantern/comments.py`, `lantern/data/comments.toml`: Comment syntax table for 75+ file types and labelled comment extraction.
- `lantern/readability.py`: LaTeX `\codemap` identifier-to-math mapping, glossary UTF-16 match indexing, boilerplate folding spans, cross-reference `mentions`.
- `lantern/reviews.py`: Reader review notes/flags CRUD, LWW + tombstone merge, JSON/SQLite import/export.
- `lantern/diff.py`: Structural commit/DB diff engine, layer-break detection, unified patches, PR Markdown, CI gating.
- `lantern/trace.py`: Multi-hop upstream/downstream blast radius (`impact`) and shortest paths (`paths`).
- `lantern/build.py`, `lantern/export.py`: Offline viewer compiler (`build_dir()`, `build()`), Graphviz SVG runner, LaTeX `MathRenderer`, ZIP/bundle exporter and `extract`.
- `lantern/server.py`, `lantern/static/`: Legacy live index viewer (`lantern serve`).
- `lantern/assist/`: Local AI assistant bridge (`server.py`, `context.py`, `harnesses.py`).
- `lantern/mcp.py`: Read-only MCP stdio server.
- `lantern/viewer/`: Primary offline SPA (`page.html`, `viewer.js`, `viewer.css`, `assistant.js`, `assistant.css`).

---

## 2. Language-Neutral IR (`lantern/model.py` & `lantern/kinds.py`)

Every language backend produces an `IndexData` instance containing four record types plus optional per-function statement trees:

- **`SymbolRec`**:
  - `key`: stable unique key across the backend run (for example USR, module-qualified path, or `path::qname`)
  - `qname`: human-readable qualified name (for example `pkg.Class.method`)
  - `name`: short display name
  - `kind`: canonical symbol kind from `lantern/kinds.py` (such as `function`, `method`, `class`, `struct`, `interface`, `trait`, `enum`, `namespace`, `module`, `variable`, `field`, `constant`, `typedef`, `type_alias`, `macro`)
  - `file`: repo-relative POSIX path
  - `start_line`, `start_col`, `end_line`, `end_col`: 1-based line/column extents
  - `signature`, `doc`, `code_hash`
- **`OccRec`**: symbol occurrence (`symbol_key`, `file`, `line`, `col`, `end_col`, `role` in `definition|declaration|reference`, optional `enclosing_key`).
- **`RelRec`**: directed edge (`src_key` or `src_file`, `dst_key` or `dst_file`, `kind` in `calls|uses|inherits|overrides|includes`, optional `file`, `line`).
- **`FactRec`**: extra structured metadata (`kind`, `value`, optional `symbol_key`, `file`, `line`, `source`). Standard backend kinds include `entry_point`, `external_use`, `test_case`, `test_scope`, and `visibility`.
- **Statements**: parent-indexed dicts attached to functions (`id`, `parent`, `kind`, `start_line`, `end_line`, `text`/`label`), loaded into the `statements` table and consumed by `viewer.js` CFGs, `precompute.py`, and `fill.py`.

---

## 3. Adding a New Language Backend

All non-C/C++ backends are pure Python 3.11+ stdlib so Lantern stays zero-dependency.

1. **Create the backend module**: add `lantern/backends/<lang>_backend.py` (or package `lantern/backends/<lang>/`) exposing a duck-typed backend object/module with:
   - `name: str` (for example `"kotlin"`)
   - `available(cfg: Config) -> tuple[bool, str]` (return `(True, "")` for pure-stdlib backends)
   - `run(repo: str, cfg: Config, files: list[str], log) -> IndexData`
2. **Register extensions and ordering in `lantern/config.py`**:
   - Add `<lang>` and its file extensions to `LANGUAGE_EXTENSIONS`.
   - Add `<lang>` to `CODE_LANGUAGES_ORDER` (or config languages if it is a data format).
   - If the language has manifest files needed for resolution (like `Cargo.toml`, `go.mod`, `Package.swift`), ensure `Config.wanted()` or the backend reads them cleanly.
3. **Wire dispatch in `lantern/index.py`**:
   - Route `<lang>` files in `run_index()` to your backend and merge its `IndexData` into the combined index.
4. **Ensure comment syntax exists in `lantern/data/comments.toml`**:
   - Verify or add a `[types.<lang>]` entry with `extensions`, `line`, `block`, `doc_line`/`doc_block`, and `directives`.
5. **Ensure viewer syntax highlighting recognizes the language**:
   - Check `lantern/viewer/viewer.js` tokenizer language mapping if the language uses new extensions or keywords.
6. **Add tests**:
   - Create `tests/test_<lang>_backend.py` covering symbol extraction, occurrences, relationships (`calls`, `uses`, `inherits`, `includes`), statement trees/CFGs, end-to-end `lantern build`, and `node tests/viewer_smoke.js`.

---

## 4. Writing a Project Plugin

Project plugins add custom module grouping and domain-specific facts without modifying Lantern itself.

Configure in `lantern.toml`:

```toml
[plugin]
module = "tools/lantern_plugin.py"   # Repo-relative file path or importable dotted module name
custom_flag = "value"                # Exposed to the plugin as ctx.options["custom_flag"]
```

Implement any subset of these optional hooks:

```python
NAME = "myproject"  # Stored as facts.source

def module_of(path: str) -> str | None:
    """Return a module name for a repo-relative path, or None to fall back to lantern.toml."""
    if path.startswith("services/billing/"):
        return "billing"
    return None

def facts(ctx):
    """Yield project-specific facts after index.sqlite is populated.

    ctx exposes: ctx.repo, ctx.config, ctx.db (sqlite3.Connection),
    ctx.commit_id, and ctx.options (dict).
    """
    rows = ctx.db.execute(
        "SELECT key, file_id FROM symbols WHERE name LIKE 'handle_%'"
    ).fetchall()
    for key, _ in rows:
        yield {
            "kind": "http_handler",
            "value": key,
            "symbol": key,
        }
```

Facts emitted with `kind = "test_case"` or related test kinds are automatically picked up by `lantern/prepare/testcases.py`.

---

## 5. Customizing or Adding LLM Backends

### Zero-Code Options

1. **Custom shell adapter (`cmd:<command>`)**:
   ```bash
   lantern build . --llm "cmd:./scripts/my_llm_adapter.py"
   ```
   Lantern writes a JSON object `{"system": ..., "prompt": ..., "schema": ..., "tier": "high"|"fast", "model": ...}` to stdin and expects a JSON object matching `schema` on stdout.
2. **Any OpenAI-compatible HTTP endpoint**:
   ```bash
   lantern build . --llm "http://127.0.0.1:8080/v1@my-model" --api-key-env MY_LOCAL_KEY
   ```

### Code-Level Provider Registration

1. Add a `ProviderSpec` entry to `PROVIDERS` in `lantern/llm_config.py` (specifying `id`, `backend_name`, `category`, default `high`/`fast` models, env var or binary name, and probe behavior).
2. Implement an `LLMBackend` subclass in `lantern/generate/llm.py` implementing stateless JSON-schema completion (with zero workspace write tools enabled during generation) and wire it into `make_backend()`.
3. Responses are automatically cached by `ResponseCache` using a SHA-256 key over backend, model, system prompt, user prompt, and JSON schema.

---

## 6. Knowledge Generation Internals (`lantern/generate/`)

- **Four-regime file extraction (`evidence_extract.py`)**:
  - `small`: files under `small_file_lines` are sent in full.
  - `documented`: files with high doc-symbol/comment ratios (`doc_symbol_ratio`, `doc_comment_ratio`) send declarations, doc comments, and sampled verification lines (`doc_verify_lines`).
  - `opaque`: large undocumented files use sublinear stratified sampling (`sample_base_lines + sample_sqrt_coeff * sqrt(lines)`, capped by `sample_max_lines` across `sample_strata`).
  - `multi-role`: files spanning multiple modules/roles preserve role boundaries.
- **Deterministic precomputation (`precompute.py`)**: Computes condensed strongly connected components (SCCs) for topological ordering, Louvain concept dossiers, function pre-slicing from statement trees, glossary term candidates, entry-point runpath stages, and specificity-mass edge budgets so LLM calls stay bounded even on large repos.
- **Context auto-scaling (`settings.py`)**: Setting `llm_context_tokens` in `[generate]` (or passing `--llm-context-tokens`) scales batch token/card budgets idempotently while respecting explicit overrides.
- **Validation & repair (`driver.py`)**: Every LLM JSON response is checked against its `QuerySpec` schema and index-grounded domain checks; invalid responses get at most one targeted repair turn before falling back cleanly.

---

## 7. Programmatic Python API

Other Python tools and agent scripts can import Lantern modules directly:

```python
from lantern.workspace import run_pipeline
from lantern.trace import TraceGraph
from lantern.diff import resolve_and_compute_diff
from lantern.assist.context import ContextBuilder
from lantern.mcp import LanternMCPServer

# 1. Run full pipeline programmatically (Level 0 deterministic build)
result = run_pipeline(
    repo=".",
    level=0,
    llm="none",
)

# 2. Query multi-hop blast radius and shortest paths
graph = TraceGraph(".lantern/lantern.sqlite")
impact = graph.impact("lantern/build.py", kind="file", direction="callers", depth=3)
paths = graph.paths("lantern/cli.py", "lantern/kdb.py", kind="file", max_depth=6)

# 3. Compute structural diff against a git revision
diff_data = resolve_and_compute_diff(repo=".", rev_a="HEAD~1", rev_b="HEAD")

# 4. Build a budgeted AI context bundle or run read-only DB tools
ctx_builder = ContextBuilder(".lantern/lantern.sqlite")
hits = ctx_builder.run_tool("search_index", {"query": "run_pipeline", "limit": 10})

# 5. Invoke MCP tools in-process without spawning a subprocess
mcp = LanternMCPServer(".lantern/lantern.sqlite")
arch = mcp.call_tool("get_architecture", {})
```

Lower-level stage entrypoints:
- `lantern.index.run_index(...)`
- `lantern.prepare.prepare(...)`
- `lantern.generate.driver.plan_all_levels(...)` / `run_generation(...)`
- `lantern.kdb.build_db(...)`
- `lantern.build.build_dir(...)` / `build(...)`

---

## 8. Viewer & Chunk Bundle Internals (`lantern/viewer/`)

- **Chunk protocol**: `build_dir()` emits `index.html` plus `data/*.js` scripts that call:
  ```js
  window.__LANTERN_CHUNK__("data/f_001.js", { /* payload */ });
  ```
  `viewer.js` dynamically injects `<script>` tags on demand, resolves a promise per chunk, and caches payloads in memory.
- **Public in-browser bridge (`window.__LANTERN_API__`)**: Exposed by `viewer.js` and consumed by `assistant.js` (and custom browser extensions/scripts) for reading current route/selection/focus, querying index/symbols/files/graph/equations in-browser, and dispatching spatial UI actions (`annotate`, `highlight`, `tour`, `replace_note`, `navigate`).
- **Smoke test harness (`tests/viewer_smoke.js`)**: Runs the compiled `index.html` + `data/*.js` inside a Node.js `vm` minimal DOM without needing a real browser, walks every generated hash route (`#`, `#c/*`, `#L`, `#l/*`, `#d/*`, `#f/*`, `#code/*`, `#s/*`) in both Panes and Canvas modes, and asserts non-empty rendering, keyboard shortcuts, and interaction logging. Always run `node tests/viewer_smoke.js <path/to/index.html>` after modifying `lantern/viewer/*` or `lantern/build.py`.
