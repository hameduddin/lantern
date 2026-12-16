# Lantern CLI & Configuration Reference

Complete reference for Lantern CLI commands, exit codes, `lantern.toml`, `~/.config/lantern/config.toml`, environment variables, LLM specs, and scoping selectors.

---

## 1. Global Flags

```bash
lantern -h | --help        # Tier 1 & Tier 2 commands
lantern --help-all         # Include Tier 3 plumbing commands
lantern -V | --version     # Print package version
lantern help [topic]       # Built-in manuals: llm, config, levels, plumbing, all, or any command name
lantern help --man         # Emit roff man(1) page
```

---

## 2. Tier 1: Everyday Commands

### `lantern build [path]`
Runs the 6-stage pipeline for `[path]` (default `.`) and renders `.lantern/site/` (or `.lantern/lantern.html` with `--single-file`). When `--db <kdb>` is passed without a repo path, runs Stage 6 only (legacy HTML build from an existing knowledge DB).

- **Knowledge & Planning**:
  - `--level {0,1,2,3,4}`: Knowledge generation depth (default: `1` when an LLM is active, `0` when `--llm none`).
  - `--estimate` / `--plan`: Estimate scope, calls, and token usage without calling an LLM.
  - `--json`: Machine-readable JSON output (with `--estimate`).
  - `-y`, `--yes`: Skip interactive confirmation prompts.
  - `--only <selector>`: Restrict L2-L4 generation (see Section 7).
  - `--plain`: Run the plain-English prose rewrite pass.
  - `--update`: Incremental update (reuse unchanged index/knowledge items).
  - `--diff <REV>`: Embed a structural diff against git revision `<REV>` into the viewer.
  - `--skip-documented`: Skip LLM generation for items that already have doc comments or notes.
  - `--workers N`: Parallel LLM request workers.
- **LLM Selection**:
  - `--llm <spec>`, `--llm-fast <spec>`: Primary and fast-tier LLM provider/model specs (see Section 6).
  - `--backend <name>`: Explicit backend ID (`auto`, `none`, `claude`, `claude-cli`, `codex`, `codex-cli`, `gemini-cli`, `agy`, `agy-cli`, `opencode`, `ollama`, `lmstudio`, `openrouter`, `anthropic`, `anthropic-api`, `openai`, `openai-compat`, `gemini`, `gemini-api`, `deepseek`, `cmd`).
  - `--model-high <m>`, `--model-fast <m>`, `--backend-cmd <cmd>`, `--base-url <url>`, `--api-key-env <ENV>`.
- **Output & Exports**:
  - `--dir <out_dir>`: Write chunked static site to `<out_dir>` (default `.lantern/site`).
  - `--single-file`, `--out <html_file>`: Render a single self-contained HTML file (default `.lantern/lantern.html`).
  - `--no-exports`: Skip generating sidecar `exports/*.zip` files (recommended for GitHub Pages / static web hosting).
  - `--snapshot`, `--snapshot-worktree`, `--snapshot-git`, `--embed-db`, `--snapshot-max-mb N` (default `50`): Control embedded/sidecar snapshot bundles.
  - `--keep-root`: Retain local absolute checkout root paths in the output HTML (stripped by default).
- **Advanced Overrides**:
  - `--work <dir>`, `--knowledge <dir>`, `--reviews <json|sqlite>`, `--no-fill`, `--math <dir>`, `--compdb <json>`, `--config <toml>`, `--jobs N`, `--cache <dir>`, `--dot <bin>`, `--texbin <dir>`, `--db <sqlite>`, `--repo <path>`.

### `lantern open [path]`
Opens the built viewer in your default browser.
- `--work <dir>`: Workspace path override.
- `--assist`: Start the local `lantern assist` bridge and open the auto-paired URL.
- `--llm <spec>`: LLM harness/provider override for `--assist`.
- `--port N`: Bridge port (default `8766`).
- `--no-open`: Print the URL without launching a browser.

### `lantern update [path]`
Shorthand for incremental `lantern build <path> --update`. Accepts the same knowledge, LLM, diff, and output flags as `lantern build`.

### `lantern assist [path]`
Starts the loopback `127.0.0.1` HTTP/SSE assistant bridge serving the built viewer, live streaming AI chat, SQLite review sync, and approved note persistence.
- `--llm <spec>`, `--model <m>`: Provider/model override.
- `--harness {auto,acp,claude,opencode,openai-compat}` (default `auto`): Explicitly select local harness protocol.
- `--agent <acp_cmd>`: Custom ACP-compatible stdio agent command.
- `--host <ip>` (default `127.0.0.1`), `--port N` (default `8766`).
- `--open` / `--no-open`: Control browser launch (auto-disabled when `SSH_CONNECTION` is set).
- `--db <kdb>`, `--serve <site_or_html>`, `--knowledge <dir>`, `--repo <path>`, `--work <dir>`.

### `lantern doctor [path]`
Checks Python version, Graphviz `dot`, `latex`/`dvisvgm`, `scip-clang`, repo/global config paths, detected languages, `compile_commands.json`, and available LLM providers.
- `--offline`: Skip localhost probes (Ollama / LM Studio).
- `--json`: Emit structured JSON report.

### `lantern config [path]`
Displays effective resolved configuration or creates starter TOML files.
- `--init`: Write starter `<repo>/lantern.toml`.
- `--init-global`: Write starter `~/.config/lantern/config.toml`.
- `--force`: Overwrite an existing config file.
- `--json`: Emit resolved config as JSON.

---

## 3. Tier 2: Feature Commands

### `lantern diff [rev_a] [rev_b]`
Computes a structural diff across files, symbols, dependency edges, architectural layer breaks, and affected knowledge/review items.
- Targets: `[rev_a] [rev_b]` git revisions, or `--from-db <sqlite> --to-db <sqlite>`.
- Output: default human summary, `--stat`, `--json`, `--markdown` / `--md`, `--out <file>`, `--max-items N`.
- CI gating: `--fail-on-layer-break` exits with status **`2`** if any new upward architectural layer break is introduced.
- Viewer: `--build` (and `--open`, `--force`, `--dot`) compiles an interactive diff viewer.
- Overrides: `--repo`, `--work`, `--db`, `--kdb`, `--config`, `--compdb`, `--jobs`.

### `lantern trace <target> [dst]`
Multi-hop graph query over `lantern.sqlite` or `index.sqlite`.
- With `<target>` only: computes blast radius (`impact`).
- With `<target> <dst>`: computes shortest call/dependency paths (`paths`).
- Flags: `--kind {auto,file,symbol}`, `--direction {callers,callees,both}` (default `callers`), `--downstream`, `--depth N` (default `3` for impact, `6` for paths), `--max-nodes N` (default `200`), `--max-paths N` (default `5`), `--json`, `--repo`, `--work`, `--db`.

### `lantern mcp [path]`
Runs the read-only JSON-RPC 2.0 MCP stdio server against `.lantern/lantern.sqlite` (or `--db`).
- `--print-config`: Prints ready-to-paste `mcpServers` JSON for MCP clients and exits.
- `--work <dir>`, `--db <sqlite>`.

### `lantern reviews {export,import}`
Exports or merges reader review notes/flags between JSON and SQLite using deterministic LWW (`updated_at`) + tombstone (`deleted`) merge semantics.
- `--db <sqlite>` (default `.lantern/lantern.sqlite`), `--file <path>` (required), `--include-deleted` (on `export`).

### `lantern extract <page> <outdir>`
Extracts embedded codebase files, git bundle history, or sanitized SQLite database from a single-file Lantern HTML page.
- `--force`: Allow extracting into a non-empty `<outdir>`.

---

## 4. Tier 3: Plumbing Commands

Use `lantern --help-all` or `lantern <cmd> --help` for full flag listings:

- `lantern index <repo> --db <sqlite> [--compdb ...] [--config ...] [--jobs N] [--indexer auto|scip-clang|libclang]`
- `lantern prepare <repo> --out <pkg_dir> [--index <sqlite>] [--since <old_pkg>] [--config ...]`
- `lantern packs <pkg_dir> --pack-tokens N [--knowledge ...] [--style <md>] [--pilot] [--files <csv|@file>] [--batch-files N]`
- `lantern checks <pkg_dir> <check_name> ...` where `<check_name>` is one of `concepts`, `roundtrip-sample`, `roundtrip-score`, `coverage`, `crosscheck`, `audit-sample`, `audit-score`, `questions`, `questions-score` (exits `0` pass, `1` fail)
- `lantern generate <pkg_dir> --knowledge <dir> [--level 0..4] [--only ...] [--llm ...] [--update] [--plain] [--dry-run] [--json] ...`
- `lantern plain <knowledge_dir> [--llm ...] [--only ...] [--workers N] [--batch-tokens N] [--dry-run] [--json]`
- `lantern build-db --index <sqlite> --knowledge <dir> --out <kdb> [--math ...] [--pdf ...] [--commit ...] [--config ...] [--reviews ...]`
- `lantern reanchor --knowledge <dir> --repo <repo> [--index ...] [--rev ...] [--dry-run]` (exits `2` if any region fails to re-anchor)
- `lantern stamp --knowledge <dir> --repo <repo> --index <sqlite> [--dry-run]`
- `lantern check --knowledge <dir> --index <sqlite> --repo <repo> [--math ...] [--config ...]` (exits `1` on errors)
- `lantern fill-regions --knowledge <dir> --index <sqlite> --repo <repo> [--dry-run] [--config ...]`
- `lantern info --db <sqlite>`
- `lantern serve --db <sqlite> [--host 127.0.0.1] [--port 8765] [--commit ...]` (legacy Cytoscape/CodeMirror live viewer)
- `lantern run <repo> (--out <html_file> | --dir <out_dir>) ...` (legacy full-pipeline alias)

---

## 5. Configuration Files (`lantern.toml` and Global Config)

### Lookup Order
1. `--config <path>`
2. `<repo>/lantern.toml`
3. `<repo>/docs/lantern/lantern.toml`
4. Auto-detected defaults

Unknown top-level sections in `lantern.toml` are rejected to catch typos early.

### Complete `lantern.toml` Example

```toml
[project]
name = "My Project"
description = "Short project summary"

[index]
languages = ["python", "typescript", "rust", "go", "java", "swift", "cpp", "c", "toml", "json", "yaml"]
indexer = "auto"                      # auto | scip-clang | libclang
llvm_prefix = "/opt/homebrew/opt/llvm" # Linux example: "/usr/lib/llvm-18"
compile_commands = "build/compile_commands.json"

# Optional per-language path filters
[index.python]
paths = ["src/**/*.py", "tests/**/*.py"]

[paths]
keep_default_exclude = true
exclude = ["vendor/**", "generated/**", "docs/lantern/**"]
include = []

[modules]
depth = 2

# Or explicit module rules:
# [[modules]]
# name = "core"
# match = ["src/core/**"]

[plugin]
module = "tools/lantern_plugin.py"
# Any extra keys are passed as ctx.options

[conventions]
libraries = ["pytest", "numpy"]
check_calls = ["assert_valid", "require"]
log_calls = ["logger.debug", "logger.info"]
comment_labels = ["TODO", "FIXME", "NOTE", "HACK", "SAFETY"]

# Optional custom comment type override:
# [conventions.comments.myext]
# extensions = ["myext"]
# line = ["#"]

[math]
dir = "docs/math"
pdf = "docs/math/paper.pdf"
code_tag = "EQ"                       # Matches [EQ label] tags in source comments
macros = ["docs/math/macros.tex"]

[prepare]
# Thresholds for prepare/util.py (hub limits, mass-commit cutoffs, digest budgets)

[generate]
# Tunable parameters from lantern/generate/settings.py (all optional)
llm_context_tokens = 128000           # Auto-scales batch budgets idempotently
workers = 4
batch_tokens = 24000
batch_files = 12
map_reduce_threshold = 250
small_file_lines = 120
llm_timeout = 240

[llm]
provider = "claude"                   # Or any provider ID / URL / cmd:...
model_high = "sonnet"
model_fast = "haiku"
# api_key_env = "OPENROUTER_API_KEY"  # Env var NAME only, never the secret value

[build]
single_file = false
exports = true
snapshot_max_mb = 50
dot = "dot"
texbin = "/Library/TeX/texbin"
```

### User-Global Config (`~/.config/lantern/config.toml`)

Override path with `LANTERN_CONFIG` (else `$XDG_CONFIG_HOME/lantern/config.toml`). Supports `[llm]` and `[build]` defaults across all repositories:

```bash
lantern config --init-global
```

---

## 6. Environment Variables & LLM Precedence

### Environment Variables

| Variable | Purpose |
| --- | --- |
| `LANTERN_LLM` | Default `--llm` spec across invocations |
| `LANTERN_CONFIG` | Path to user-global `config.toml` |
| `LANTERN_WORK` | Default workspace directory override (replaces `.lantern/`) |
| `XDG_CONFIG_HOME` | Standard config base directory for `lantern/config.toml` |
| `OPENROUTER_API_KEY` | OpenRouter API key |
| `ANTHROPIC_API_KEY` | Anthropic API key |
| `OPENAI_API_KEY` | OpenAI API key |
| `OPENAI_BASE_URL` | Base URL override for OpenAI-compatible endpoints |
| `GEMINI_API_KEY` | Google Gemini API key |
| `DEEPSEEK_API_KEY` | DeepSeek API key |
| `OLLAMA_API_KEY` | Optional Bearer key for Ollama proxies |
| `LMSTUDIO_API_KEY` | Optional Bearer key for LM Studio proxies |
| `SSH_CONNECTION` | Automatically disables browser auto-open in `lantern assist` |

### LLM Spec Grammar & Precedence

`--llm` accepts:
- Provider ID: `claude`, `codex`, `gemini-cli`, `opencode`, `agy`, `ollama`, `lmstudio`, `openrouter`, `anthropic`, `openai`, `gemini`, `deepseek`, `auto`, `none`
- Provider + model override: `<provider>:<model>` or `<provider>@<model>` (for example `openrouter:anthropic/claude-sonnet-4.5`, `ollama:qwen2.5-coder:32b`, `opencode:anthropic/claude-sonnet-4-5`)
- Custom OpenAI-compatible URL: `http(s)://host:port/v1[@model]`
- Custom shell adapter: `cmd:<shell-command>`

Precedence (highest to lowest):
1. CLI `--llm` / `--backend`
2. `LANTERN_LLM` environment variable
3. Repo `lantern.toml` `[llm]`
4. User `~/.config/lantern/config.toml` `[llm]`
5. Auto-detection (installed CLI binaries -> running local HTTP servers -> set API key env vars -> `none`)

---

## 7. Scoping Selectors (`--only`)

Use `--only <selector>` with `lantern build`, `lantern update`, `lantern generate`, or `lantern plain` to target specific files or knowledge areas:

- `all`: all indexed files
- `core`: non-test, non-side core files
- `stale`: only files/items whose content hash changed since last stamp
- `top:N` or `top:N%`: top-ranked files by graph centrality (for example `top:20%`, `top:25`)
- `concept:<id>`: files belonging to a specific concept subtree
- `layer:<id>`: files belonging to a specific architectural layer
- `<glob>`: repo-relative path glob (for example `src/core/**/*.rs`)
