# Lantern Architecture

This document describes Lantern's 6-stage pipeline, workspace layout, SQLite database schemas, knowledge directory format, offline viewer compilation, live assistant bridge, MCP server, and security boundaries.

## 1. Six-Stage Pipeline

`lantern build <repo>` (orchestrated by `lantern/workspace.py:run_pipeline()`) runs six stages in order. Each stage reads well-defined artifacts from the previous stage and can also be invoked independently through the Tier 3 plumbing commands.

```text
Repository source + git history + lantern.toml
   |
   v
[1] Index (lantern/index.py + lantern/backends/*)
   |  -> .lantern/index.sqlite (schema.sql)
   v
[2] Prepare (lantern/prepare/*)
   |  -> .lantern/pkg/ (MANIFEST.json, skeleton/, evidence/, docs/, history/, tests/, build/, digest/)
   v
[3] Generate / Load Knowledge (lantern/generate/* or docs/lantern/)
   |  -> docs/lantern/ (if present) or .lantern/knowledge/
   v
[4] Anchor, Fill & Check (lantern/reanchor.py, fill.py, check.py)
   |  -> re-anchored regions, deterministic statement fill-regions, SHA-256 stamps, validation
   v
[5] Build Knowledge DB (lantern/kdb.py)
   |  -> .lantern/lantern.sqlite (schema.sql + knowledge_schema.sql + FTS5 + math + readability + reviews + diff + tours)
   v
[6] Render Offline Viewer (lantern/build.py + lantern/export.py)
      -> .lantern/site/ (index.html + data/*.js + exports/*.zip)
      or .lantern/lantern.html (--single-file)
```

### Stage Responsibilities

1. **Index (`lantern index`)**: Collects repository files (respecting git tracking when available, plus `[paths]` exclude/include globs), dispatches each language to its backend, merges symbol/occurrence/relationship/statement/fact records into a language-neutral IR (`lantern/model.py`), runs any configured `[plugin]`, and loads `index.sqlite`.
2. **Prepare (`lantern prepare`)**: Computes deterministic structural evidence from `index.sqlite`, git history, documentation files, test cases, and optional CMake File API / CTest metadata. Produces a reproducible `pkg/` directory with `MANIFEST.json` content hashes and incremental `--since` staleness tracking. Computes Louvain clusters, PageRank centrality, utility hubs, SCC layers, dependency cycles, change coupling (filtering mass commits), test co-coverage, and token-capped digests.
3. **Generate (`lantern generate`)**: Produces layered knowledge JSON files:
   - Level 0 (`baseline.py`): deterministic baseline with zero LLM calls.
   - Level 1 (`driver.py` + `precompute.py` + `queries.py`): project goals, concept tree (flat or top-down map-reduce above `map_reduce_threshold=250` core atoms), flows, layers, folder notes, glossary.
   - Level 2: batched metadata-backed file summaries.
   - Level 3: source-backed file notes and public symbol documentation (using four-regime extraction in `evidence_extract.py`).
   - Level 4: fine-grained function walkthrough regions.
   - Optional `--plain` rewrite pass (`plain.py`).
   - All LLM responses are cached by SHA-256 in `.lantern/llm-cache/<hh>/<hash>.json`.
4. **Anchor, Fill & Check (`reanchor`, `fill-regions`, `stamp`, `check`)**: Re-anchors region line ranges after edits, fills uncovered statement lines deterministically when statement trees exist, stamps SHA-256 hashes and citation snapshots, and verifies every citation (`[[...]]`) against the index and working tree via `lantern/citations.py`.
5. **Build Knowledge DB (`lantern build-db`)**: Merges `index.sqlite`, the knowledge directory, LaTeX math anchors/`\codemap` mappings, repository Markdown/RST/LaTeX docs, comment/boilerplate/glossary readability spans, project statistics, reader reviews, tours, optional structural commit diff (`--diff <REV>`), and an SQLite FTS5 search table into `lantern.sqlite`.
6. **Render Viewer (`lantern build --db`)**: Compiles Graphviz SVGs (`dot`), renders LaTeX display/inline equations to SVG (`latex` + `dvisvgm`, cached in `.lantern/math-cache/`), bundles `lantern/viewer/` assets (`page.html`, `viewer.js`, `viewer.css`, `assistant.js`, `assistant.css`), redacts secret-looking values in indexed config files, strips local checkout root paths by default, and emits either a chunked static site (`.lantern/site/`) or a single HTML file (`.lantern/lantern.html`).

---

## 2. Workspace Layout

```text
<repo>/
  lantern.toml                  # Optional repository config (or docs/lantern/lantern.toml)
  docs/lantern/                 # Optional git-tracked curated knowledge (preferred over .lantern/knowledge/)
    project.json
    concepts.json
    layers.json
    glossary.json               # Optional domain glossary
    folders.json                # Optional folder summaries
    tours.json                  # Optional guided walkthrough tours
    files/<rel/path>.json       # Per-file note, symbols{}, regions[], facts[]
  .lantern/                     # Generated workspace (contains CACHEDIR.TAG, excluded from indexing)
    CACHEDIR.TAG
    index.sqlite                # Stage 1 index database
    pkg/                        # Stage 2 structural evidence package
    knowledge/                  # Stage 3 fallback knowledge directory when docs/lantern/ is absent
    llm-cache/<xx>/<sha>.json   # Content-addressed stateless LLM response cache
    math-cache/                 # Cached LaTeX -> SVG equation renders
    diff-cache/                 # Cached historical git-revision indexes for --diff
    lantern.sqlite              # Stage 5 merged knowledge database
    site/                       # Stage 6 default chunked offline viewer
      index.html
      data/v_*.js               # Diagram view chunks
      data/f_*.js               # Source file chunks
      data/m_*.js               # Pre-rendered math SVG chunks
      data/d_*.js               # Repository doc chunks
      data/diff_patches.js      # Optional unified diff patches
      exports/*.zip             # Sidecar exports (omitted with --no-exports)
    lantern.html                # Stage 6 single-file output (--single-file)
```

---

## 3. SQLite Database Schemas

### Index Database (`lantern/schema.sql`)

Tables populated during `lantern index`:
- `meta`: schema metadata (`schema_version`, build timestamps, tool versions).
- `projects`, `commits`: repository and git commit records (multi-commit capable).
- `modules`: logical modules derived from `[modules]` rules or project plugin `module_of()`.
- `files`: indexed file paths, language key, full source text, `sha256`, `git_blob`, line count, `modified`, `module_id`.
- `symbols`: backend-stable `key`, qualified name (`qname`), display `name`, `kind` (from `lantern/kinds.py`), file span (`start_line`, `start_col`, `end_line`, `end_col`), `signature`, `doc`, `code_hash`.
- `occurrences`: `definition`, `declaration`, and `reference` locations with innermost `enclosing_id`.
- `relationships`: directed edges (`calls`, `uses`, `inherits`, `overrides`, `includes`) with source/target symbols or files and call/use site line numbers.
- `statements`: parent-indexed control-flow and statement trees inside functions (`for`, `range_for`, `while`, `do`, `if`, `else`, `switch`, `case`, `try`, `catch`, `block`, `return`, `break`, `continue`, `decl`, `call`, `assign`, `throw`, `expr`). Powers client-side CFGs, function pre-slicing, and `fill-regions`.
- `facts`: structured facts emitted by language backends (`entry_point`, `external_use`, `test_case`, `test_scope`, `visibility`) or project plugins.

### Merged Knowledge Database (`lantern/knowledge_schema.sql`)

Copies all index tables and adds:
- **Knowledge items & provenance**: `knowledge_meta`, `provenance`, `project_note`, `concepts`, `concept_members`, `flows`, `layers`, `layer_members`, `file_notes`, `symbol_notes`, `regions`, `extra_files`.
- **Math & readability**: `math_labels`, `math_aux`, `math_anchors`, `im_tags`, `symbol_math`, `symbol_math_problems`, `glossary`, `glossary_matches`, `boilerplate`, `folders`, `mentions`, `mention_ambiguous`, `links`.
- **Viewer features & search**: `search` (FTS5 virtual table), `review_notes` (preserved across rebuilds), `project_docs`, `statistics`, `commit_diffs`, `tours`.
- **Built-in SQL views**: `stale_items`, `unreviewed_items`, `functions_without_regions`, `unresolved_links`, `symbol_math_by_identifier`, `symbol_math_unmatched`.

### Stable Target ID Grammar

Knowledge notes, provenance records, links, and reader review notes address entities using canonical target IDs:

| Entity | Target ID Format |
| --- | --- |
| Project root | `top` |
| Concept | `concept:<concept_id>` |
| Data flow | `flow:<from_id>><to_id>` |
| Layer | `layer:<layer_id>` |
| Folder | `folder:<rel/dir>` |
| File | `file:<rel/path>` |
| Specific line | `file:<rel/path>:<line>` |
| Symbol | `symbol:<qname>@<rel/path>` |
| Walkthrough region | `region:<rel/path>:<start>-<end>` |
| Equation | `eq:<latex_label>` |
| Project document | `doc:<rel/path>` |

---

## 4. Knowledge Directory Format (`docs/lantern/`)

When `<repo>/docs/lantern/` exists, Lantern treats it as the canonical curated knowledge source (git-tracked alongside the code) instead of `.lantern/knowledge/`.

- **`project.json`**: `format = 1`, top-level project summary (`note`, `lede`), optional settings, loose facts, and provenance.
- **`concepts.json`**: `concepts[]` (tree with `id`, `parent`, `title`, `lede`, `note`, `order`, and leaf `members[]` file paths) and `flows[]` (`from`, `to`, `label`, `note`).
- **`layers.json`**: `layers[]` ordered from foundation to top-level (`id`, `title`, `order`, `side`, `lede`, `note`, `members[]`). Upward dependencies between layers are flagged as architectural layer breaks.
- **`glossary.json`**: domain terms, aliases, and definitions matched into source code and prose via UTF-16 spans (`lantern/readability.py`).
- **`folders.json`**: per-directory summaries shown in the Files view.
- **`tours.json`**: guided multi-step walkthroughs (`id`, `title`, `summary`, `steps[]` targeting routes/files/lines).
- **`files/<rel/path>.json`**: per-file `lede`, `note`, `sha256`, `symbols{}` map keyed by qualified name, `regions[]` (`start`, `end`, `kind`, `note`, `sha256`), and optional `facts[]`.

### Citation Grammar (`lantern/citations.py`)

Notes support inline verified citations enclosed in double brackets:
- `[[path/to/file.py]]`: file reference
- `[[path/to/file.py:10-25]]`: line range reference (hashed by `lantern stamp` and verified by `lantern check` / `reanchor`)
- `[[qualified.symbol]]` or `[[symbol@path/to/file.py]]`: symbol reference
- `[[eq:label]]`: LaTeX equation reference

The same resolver (`lantern/citations.py`) powers `lantern check`, `lantern build-db`, `lantern checks`, and the viewer.

---

## 5. Offline Viewer Architecture & Static vs. Live Modes

### Chunked Static Site vs. Single-File HTML

- **Chunked site (default, `--dir`)**: `index.html` embeds core metadata, layout structure, and JS/CSS, while heavy payloads (diagram SVGs, file source + statements, math SVGs, docs, diff patches) live in `data/*.js`. Each chunk calls `window.__LANTERN_CHUNK__(relPath, payload)`. Because chunks load via `<script src="...">` rather than `fetch()`, the site works identically on `file://`, GitHub Pages, Cloudflare Pages, S3, and local HTTP servers.
- **Single-file (`--single-file` / `--out`)**: Inlines all chunks and optional base64-encoded exports into one standalone HTML file.

### Pre-Rendered Math & Client-Side CFGs

- **Equations**: No KaTeX or MathJax runtime is required. `MathRenderer` (`lantern/build.py`) runs `latex` + `dvisvgm` at build time, caches SVGs by SHA-256, and splits long display equations at semantic break points so `viewer.js` can reflow them responsively. If TeX is unavailable, raw LaTeX source is shown cleanly.
- **Control-Flow Graphs**: Built dynamically in the browser (`viewer.js:buildCfgIR`, `renderCfgSvg`) from the indexed `statements` tree for each function, with boilerplate filtering, node folding, click-to-code sync, and sticky-note badges.

### Feature Matrix: Static Hosting vs. Local `lantern assist` Bridge

| Capability | Static HTTPS (GitHub Pages / CDN) | Static `file://` | Local `lantern assist` Server |
| --- | --- | --- | --- |
| All 10 views, Panes & Canvas layouts, Graphviz diagrams, CFGs, pre-rendered LaTeX SVGs | Full | Full | Full |
| Chunked on-demand loading (`data/*.js`) | Full | Full | Full |
| Prefix search (`f:`, `s:`, `fn:`, `type:`, `c:`, `l:`, `d:`, `t:`, `r:`, `diff:`) | Full (in-browser) | Full (in-browser) | Full |
| Full-text `code:` search | Works (loaded chunks + 1-click load all) | Works | Enhanced (SQLite `/api/search`) |
| Review notes, sticky badges, JSON export/import | Works (`localStorage` + baked `D.reviews`) | Works (`localStorage`) | Enhanced (auto-syncs to SQLite) |
| AI Assistant via OpenRouter OAuth PKCE | Full | Paste key only | Full |
| AI Assistant via direct API key (OpenRouter, OpenAI, Anthropic, Gemini) + 5 in-browser tools + 5 spatial actions | Full (BYOK in browser) | Full | Full |
| AI Assistant via local CLI agents (`claude`, `codex`, `gemini`, `opencode`, `agy`, ACP) | Unavailable | Unavailable (unless `lantern assist` is running) | Full (SSE `/api/chat`) |
| Save AI explanations back into `docs/lantern/` | Unavailable | Unavailable | Full (`POST /api/save-note`) |
| Export sanitized SQLite DB with live reviews | Static sidecar ZIP only | Static sidecar ZIP only | Full (`POST /api/export-db`) |

---

## 6. Live Assistant Bridge & MCP Server

### Live Assistant Bridge (`lantern/assist/`)

- `assist/server.py`: Loopback HTTP/SSE server (default `127.0.0.1:8766`) serving the built viewer alongside authenticated API routes (`/api/health`, `/api/pair`, `/api/events`, `/api/context`, `/api/tool`, `/api/chat`, `/api/approve`, `/api/save-note`, `/api/reviews`, `/api/search`, `/api/export-db`, `/api/export-codebase`, `/api/switch-agent`).
- `assist/context.py`: 5-tier budgeted context builder combining project orientation, active viewer focus, recency-weighted attention trail/friction signals, and delta compression, backed by 5 read-only DB tools (`search_index`, `get_symbol`, `read_lines`, `get_graph_neighbors`, `get_equation`).
- `assist/harnesses.py`: Streaming drivers for `ClaudeStreamHarness`, `ACPHarness` (JSON-RPC 2.0 ACP over stdio for `codex --acp`, `gemini --experimental-acp`, `agy acp`, `opencode acp`, or custom `--agent`), `OpenCodeHarness` (`opencode serve`), and `OpenAICompatStreamHarness` (Ollama, LM Studio, OpenRouter, OpenAI, DeepSeek).

### Read-Only MCP Server (`lantern/mcp.py`)

- Implements JSON-RPC 2.0 over stdio supporting both newline-delimited JSON and LSP `Content-Length` framing.
- Watches `lantern.sqlite` mtime/inode and automatically reloads its read-only SQLite connection after `lantern build` or `lantern update`.
- Exposes 9 read-only tools and 3 resources (see [docs/agents.md](agents.md)).

---

## 7. Security Boundaries

1. **No API keys written to disk**: Lantern reads provider API keys strictly from process environment variables at invocation time. Config files store only `api_key_env` variable names.
2. **Loopback-only assistant bridge with auth**: `lantern assist` binds to `127.0.0.1` by default, validates `Host` and CORS headers, generates a one-time pairing code (`XXX-NNN` via `secrets`) and bearer token (`X-Lantern-Token` / `Authorization`), and locks out pairing after 5 failed attempts.
3. **Read-only MCP**: `lantern mcp` opens `lantern.sqlite` read-only and never modifies files or executes shell commands.
4. **Secret redaction in config indexing**: `lantern/backends/config_backend.py` and `lantern/build.py` automatically redact secret-looking values (tokens, passwords, private keys, API keys) in indexed TOML, JSON, and YAML files before storing or rendering them.
5. **Local path stripping**: Built viewer outputs strip absolute local checkout root paths by default (`keep_root=False`) so published static sites do not leak developer machine paths.
