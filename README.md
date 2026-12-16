# Lantern

Lantern indexes a codebase into SQLite, prepares structural evidence, optionally builds layered architectural and code knowledge, and compiles an offline interactive HTML viewer plus a read-only MCP server for AI agents.

It requires **Python 3.11+ with zero third-party Python dependencies** (pure standard library).

- **12 languages**: C, C++, Python, TypeScript, JavaScript, Rust, Go, Java, Swift, TOML, JSON/JSONC, and YAML.
- **Offline static viewer**: compiles to a chunked static site (`.lantern/site/`) or a single self-contained HTML file (`.lantern/lantern.html`). Works directly over `file://`, GitHub Pages, Cloudflare Pages, or any static host with no CDN or backend required.
- **Interactive architecture and code views**: Graphviz concept flowcharts, architectural layers/matrix/focus views with upward layer-break detection, folder trees and dependency diagrams, annotated code with margin notes, client-side control-flow graphs (CFGs), pre-rendered LaTeX-to-SVG equations, guided tours, multi-hop impact/path tracing, structural commit diffs, and sticky-note review queues.
- **Built for both humans and AI agents**: ships a read-only Model Context Protocol server (`lantern mcp`), a local streaming assistant bridge (`lantern assist`) for Claude Code, Codex, Gemini CLI, OpenCode, Antigravity (`agy`), Ollama, LM Studio, and cloud APIs, plus deterministic evidence packages (`lantern prepare`, `lantern packs`, `lantern checks`) for autonomous agent workflows.

---

## Installation

### Core Runtime

- **Python 3.11+** (zero runtime third-party Python dependencies).

Choose whichever installation method fits your workflow:

#### 1. `uv` (recommended for global CLI install or one-shot runs)

```bash
# Install globally directly from GitHub
uv tool install git+https://github.com/hameduddin/lantern.git

# Or install globally in editable mode from a local clone (stays in sync with git pulls/edits)
git clone https://github.com/hameduddin/lantern.git
uv tool install --editable ./lantern

# Or run one-shot without installing permanently via uvx
uvx --from git+https://github.com/hameduddin/lantern.git lantern doctor
```

#### 2. `pipx` (isolated global CLI install)

```bash
# Install directly from GitHub
pipx install git+https://github.com/hameduddin/lantern.git

# Or install in editable mode from a local clone
git clone https://github.com/hameduddin/lantern.git
pipx install -e ./lantern
```

#### 3. `pip` inside a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate

# From GitHub
pip install git+https://github.com/hameduddin/lantern.git

# Or editable from a local clone
git clone https://github.com/hameduddin/lantern.git
pip install -e ./lantern
```

*(On systems using Homebrew or distro-managed Python that enforce PEP 668, prefer `uv`, `pipx`, or a virtual environment over global `pip install`.)*

#### 4. Zero-install (run directly from a clone)

Because Lantern uses only the Python standard library, you can run it without installing anything:

```bash
git clone https://github.com/hameduddin/lantern.git
./lantern/bin/lantern --version
# Or via Python module invocation from inside the clone:
python3 -m lantern --version
```

You can also symlink `bin/lantern` onto your `PATH` (for example `ln -s /path/to/lantern/bin/lantern ~/.local/bin/lantern`).

Verify any installation with:

```bash
lantern --version
lantern doctor
```

### Optional External Tools

Lantern runs without these tools and degrades gracefully when they are absent:

| Tool | Used for | macOS (Homebrew) | Ubuntu / Debian |
| --- | --- | --- | --- |
| **Graphviz (`dot`)** | Architecture and concept flowcharts | `brew install graphviz` | `sudo apt install graphviz` |
| **LLVM / `libclang`** | C and C++ indexing (with `compile_commands.json`) | `brew install llvm` | `sudo apt install libclang-dev clang` |
| **`scip-clang`** | Alternative C/C++ indexer (`--indexer scip-clang`) | See [sourcegraph/scip-clang](https://github.com/sourcegraph/scip-clang) | Same |
| **TeX (`latex` + `dvisvgm`)** | Build-time LaTeX equation rendering to inline SVG | `brew install --cask mactex-no-gui` | `sudo apt install texlive-latex-base dvisvgm` |
| **Node.js (`node`)** | Running the viewer smoke test (`tests/viewer_smoke.js`) | `brew install node` | `sudo apt install nodejs` |

On Linux where `libclang` is installed outside `/opt/homebrew/opt/llvm`, set `[index] llvm_prefix` in `lantern.toml` (for example `/usr/lib/llvm-18`). On Windows, pure-stdlib backends (Python, TypeScript, JavaScript, Rust, Go, Java, Swift, TOML, JSON, YAML) work with Python 3.11+ directly, and Graphviz/TeX binaries can be passed via `--dot` / `--texbin` or added to `PATH`.

---

## Quick Start

### Interactive Build (Recommended First Run)

Change into any repository and run `lantern build .` without a `--level` flag:

```bash
cd /path/to/your-repo
lantern build .
```

In an interactive terminal, Lantern runs indexing and structural preparation first (local and free), then displays a table comparing **Levels 0 through 4** with exact query counts and estimated input tokens for your detected LLM backend. You pick a level (or cancel) before any LLM call is made.

Useful companion commands:

```bash
# Inspect detected tools, languages, and LLM backends
lantern doctor .

# Preview the level table and token estimate without prompting or calling an LLM
lantern build . --estimate
lantern build . --estimate --json

# Skip the interactive prompt and use the default level (Level 2 when an LLM is configured, else Level 0)
lantern build . --yes

# Build completely offline with zero LLM calls (deterministic baseline only)
lantern build . --level 0

# Open the compiled viewer (.lantern/site/index.html)
lantern open .

# Incrementally refresh after making code changes
lantern update .
```

### Full Non-Interactive Build and Open (All-in-One Command)

Once you know the depth and models you want, you can run a full Level 4 build and launch the viewer with the live local AI assistant in one non-interactive command:

```bash
lantern build . --level 4 --workers 4 \
  --llm <provider>:<high-model> \
  --llm-fast <provider>:<fast-model> \
  && lantern open . --assist
```

What each part does:

- **`lantern build .`**: Runs all 6 pipeline stages on the repository at `.` (index, prepare, generate, fill-regions, build-db, and compile `.lantern/site/index.html`).
- **`--level 4`**: Selects the deepest knowledge level (architecture map, file notes, public symbol docs, and fine-grained function walkthrough regions). Use `0` for zero-LLM builds, `1` for architecture only, `2` for file summaries, or `3` for file and public symbol docs. Passing `--level` explicitly also skips the interactive level prompt.
- **`--workers 4`**: Runs up to 4 LLM requests in parallel during batched generation stages. Lower this (for example `--workers 2`) if your provider enforces strict concurrency or rate limits.
- **`--llm <provider>:<high-model>`**: Sets the primary (high-tier) provider and model used for architectural synthesis (`concept_tree`, `project_goals`, `layers`, `glossary`).
- **`--llm-fast <provider>:<fast-model>`**: Sets a faster or lower-cost provider/model for high-volume descriptor, file, symbol, and walkthrough batches. Optional: omit it to use the primary provider's built-in fast model.
- **`&& lantern open . --assist`**: Once the build succeeds, starts the loopback assistant bridge (`127.0.0.1:8766`) and opens the viewer in your browser with the live AI assistant and SQLite review sync connected. Omit `--assist` to open the pure offline static viewer directly.

Generic provider examples:

```bash
# OpenCode with separate high-tier and fast-tier models
lantern build . --level 4 --workers 4 \
  --llm opencode:<provider>/<high-model> \
  --llm-fast opencode:<provider>/<fast-model> \
  && lantern open . --assist

# Claude Code CLI (uses built-in sonnet / haiku tiers automatically)
lantern build . --level 4 --workers 4 --llm claude && lantern open . --assist

# Local Ollama server (zero cloud calls)
lantern build . --level 3 --workers 2 \
  --llm ollama:qwen2.5-coder:32b \
  --llm-fast ollama:qwen2.5-coder:14b \
  && lantern open .
```

To avoid repeating `--llm` flags across repositories, save global defaults once in `~/.config/lantern/config.toml` with `lantern config --init-global`.

---

## Supported Languages

All non-C/C++ backends are pure Python stdlib parsers requiring no external toolchains.

| Language | Config Key(s) | Extensions | Statements / CFGs | Extra Capabilities |
| --- | --- | --- | --- | --- |
| C / C++ | `c`, `cpp` | `.c`, `.cpp`, `.cc`, `.cxx`, `.h`, `.hpp`, `.hh`, `.hxx`, `.inl`, `.cu`, `.cuh` | Yes (`libclang`) | Uses `compile_commands.json` (`libclang` or `scip-clang`) |
| Python | `python` | `.py` | Yes | Stdlib `ast`, docstrings, calls, inheritance, imports |
| TypeScript / JS | `typescript`, `javascript` | `.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs` | Yes | Tokenizer/parser, imports, JSX/TSX, classes, interfaces |
| Rust | `rust` | `.rs` (+ `Cargo.toml`) | Yes | Cargo workspace/module resolution, traits, overrides, entry/test facts |
| Go | `go` | `.go` (+ `go.mod`) | Yes | Go 1.18+ generics, `go.mod` + `replace` resolution, external deps |
| Java | `java` | `.java` (+ Maven/Gradle) | Yes | Generics, annotations, Javadoc, package/import resolution |
| Swift | `swift` | `.swift` (+ `Package.swift`) | Yes | Nested comments, attributes, directives, entry/test facts |
| Config / Data | `toml`, `json`, `yaml` | `.toml`, `.json`, `.jsonc`, `.yaml`, `.yml` | No | Structured keys, anchors/aliases, cross-file refs, automatic secret redaction |

By default Lantern auto-detects languages present in the repository. C/C++ is included automatically when a `compile_commands.json` is detected (or `--compdb` is provided) or when no other supported code languages exist.

---

## Knowledge Levels & LLM Backends

Lantern separates deterministic structural indexing from optional LLM-authored explanations using five cumulative levels (`--level 0` through `--level 4`):

| Level | What is generated | LLM calls |
| --- | --- | --- |
| `0` | Deterministic baseline from index, README, doc comments, Louvain clusters, and SCC layers | None |
| `1` | Architecture map: project overview, concept tree, data flows, dependency layers, folder summaries, glossary | Small fixed set (O(1) / map-reduce for large repos) |
| `2` | Level 1 + metadata-backed file summaries | Batched per file |
| `3` | Level 2 + source-backed file notes and public symbol documentation | Per file / symbol batch |
| `4` | Level 3 + fine-grained function walkthrough regions | Per function / region |

Add `--plain` to run an optional plain-English prose pass, or `--only <selector>` (for example `core`, `stale`, `top:20%`, `concept:<id>`, `layer:<id>`, or a path glob) to focus generation on a subset of the repository.

### Supported LLM Providers

Pass `--llm <spec>` (or set `LANTERN_LLM` or `[llm]` in `lantern.toml` / `~/.config/lantern/config.toml`):

- **Local CLI agents**: `claude` (`claude-cli`), `codex` (`codex-cli`), `gemini-cli`, `opencode`, `agy` (`agy-cli`)
- **Local OpenAI-compatible servers**: `ollama` (`http://127.0.0.1:11434/v1`), `lmstudio` (`http://127.0.0.1:1234/v1`), or any `http(s)://host/v1[@model]`
- **Cloud APIs**: `openrouter` (`OPENROUTER_API_KEY`), `anthropic` (`ANTHROPIC_API_KEY`), `openai` (`OPENAI_API_KEY`), `gemini` (`GEMINI_API_KEY`), `deepseek` (`DEEPSEEK_API_KEY`)
- **Custom script adapter**: `cmd:<shell-command>` (reads JSON `{system, prompt, schema, tier, model}` from stdin, writes JSON to stdout)
- **Disabled**: `none` (deterministic Level 0 only)

Resolution order: CLI `--llm` / `--backend` -> `LANTERN_LLM` env var -> repo `lantern.toml` `[llm]` -> user `~/.config/lantern/config.toml` `[llm]` -> auto-detection. Lantern never writes API keys to disk; config stores only environment variable names.

---

## Offline Viewer & Live Assistant

Every build produces an interactive viewer with zero runtime external dependencies:

- **Primary views**: **Concepts** (multi-level Graphviz data-flow diagrams), **Architecture** (Layers, Dependency Matrix, Focus view with red upward layer breaks), and **Files** (compacted directory tree + folder dependency diagrams).
- **Secondary views**: **Index** (virtualized symbol/file/concept/layer index), **Docs** (rendered repository Markdown), **Tours** (step-by-step guided walkthroughs), **Stats**, **Reviews** (filterable review queue), **Trace** (multi-hop impact blast radius and shortest paths), and **Diff** (structural commit diff with unified patches when built with `--diff <REV>`).
- **Code & CFGs**: syntax-highlighted code with clickable symbol references, margin notes, boilerplate folding, Focus mode (`F`), inline equation links, and client-side control-flow graphs (CFGs) for non-trivial functions.
- **Sticky-note reviews**: right-click any diagram node, file tile, CFG block, or code line to mark status (`reviewed`, `question`, `suspect`, `follow_up`), attach notes/tags, export/import JSON, or sync back to SQLite when paired with `lantern assist`.
- **Dual layouts & shortcuts**: Panes or full-screen semantic-zoom Canvas (`V`), instant prefix search (`/`, supporting `f:`, `s:`, `fn:`, `type:`, `c:`, `l:`, `d:`, `t:`, `r:`, `diff:`, `code:`), Quick Lookup (`L`), Help (`?`).
- **Built-in AI Assistant**: bundled into every page. Works statically on HTTPS sites (like GitHub Pages) via visitor-supplied OpenRouter OAuth PKCE or direct API keys with 5 in-browser read-only tools and 5 spatial viewer actions (`annotate`, `highlight`, `tour`, `replace_note`, `navigate`). Pair with `lantern assist` locally to connect local CLI agents (`claude`, `codex`, `gemini`, `opencode`, `agy`, or any ACP agent) and persist approved notes directly into `docs/lantern/`.

### Static Hosting (GitHub Pages, Cloudflare Pages, S3)

Chunked builds load `data/*.js` via JSONP `<script>` tags (zero `fetch()` calls), strip local filesystem root paths by default, and redact secret values in indexed config files:

```bash
lantern build . --dir ./site --no-exports
```

Publish `./site/` directly to any static host.

---

## Core Commands

### Everyday

- `lantern build [path]`: Run the 6-stage pipeline and build `.lantern/site/` (or `--single-file` for `.lantern/lantern.html`).
- `lantern open [path]`: Open the built viewer (`--assist` starts the local assistant bridge).
- `lantern update [path]`: Incrementally refresh the index, stale knowledge, and viewer.
- `lantern assist [path]`: Start the loopback `127.0.0.1` HTTP/SSE assistant bridge and serve the viewer.
- `lantern doctor [path]`: Inspect Python, Graphviz, TeX, configs, repo languages, and available LLMs.
- `lantern config [path]`: Inspect effective config or scaffold `lantern.toml` (`--init`) / `~/.config/lantern/config.toml` (`--init-global`).
- `lantern help [topic]`: Built-in manuals (`llm`, `config`, `levels`, `plumbing`, `all`, or `--man`).

### Feature Commands

- `lantern diff [rev_a] [rev_b]`: Structural diff across files, symbols, dependency edges, and architectural layer breaks (`--fail-on-layer-break` exits `2` for CI gating; `--markdown` formats PR summaries; `--build` renders an interactive diff viewer).
- `lantern trace <target> [dst]`: Multi-hop upstream/downstream blast radius (`impact`) or shortest paths (`paths`) between files or symbols.
- `lantern mcp [path]`: Start the read-only JSON-RPC 2.0 MCP stdio server (`--print-config` outputs ready-to-paste `mcpServers` JSON).
- `lantern reviews {export,import}`: Export or merge reader review notes between JSON and `lantern.sqlite`.
- `lantern extract <page> <outdir>`: Extract embedded files, git history, or database from a single-file Lantern HTML page.

### Plumbing Commands

For custom pipelines and autonomous agent workflows: `lantern index`, `lantern prepare`, `lantern packs`, `lantern checks`, `lantern generate`, `lantern plain`, `lantern build-db`, `lantern reanchor`, `lantern stamp`, `lantern check`, `lantern fill-regions`, `lantern info`, `lantern serve`, `lantern run`.

---

## Using Lantern with AI Agents

1. **MCP server (recommended for coding agents)**:
   ```bash
   lantern mcp . --print-config
   ```
   Exposes 9 read-only tools (`get_architecture`, `search_index`, `search_code`, `get_symbol`, `read_lines`, `get_graph_neighbors`, `trace_impact`, `trace_paths`, `get_diff`) and 3 resources (`lantern://overview`, `lantern://tours`, `lantern://diff/latest`) over stdio JSON-RPC 2.0, auto-reloading when `lantern.sqlite` is rebuilt.
2. **Headless CLI JSON outputs**: `doctor --json`, `config --json`, `build --estimate --json`, `diff --json`, `trace --json`, and `checks`.
3. **Agent-authored curated knowledge**: Commit human- or agent-authored knowledge in `<repo>/docs/lantern/` and validate it mechanically with `lantern stamp`, `lantern check`, `lantern reanchor`, and `lantern checks`.

See [docs/agents.md](docs/agents.md) and [docs/knowledge-agent-instructions.md](docs/knowledge-agent-instructions.md) for complete workflows.

---

## Documentation

| Guide | Audience & Contents |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | 6-stage pipeline, workspace layout, SQLite schemas, `docs/lantern/` JSON formats, viewer and assist/MCP architecture, security model |
| [docs/implementation.md](docs/implementation.md) | Module map, language-neutral IR, adding a language backend, project plugins, custom LLM backends, programmatic Python API, viewer/chunk internals |
| [docs/cli-and-config.md](docs/cli-and-config.md) | Complete CLI reference (Tier 1/2/3), `lantern.toml` and global config schemas, env vars, scoping selectors, CI diff gating |
| [docs/agents.md](docs/agents.md) | MCP server integration, headless JSON CLI usage, live assistant harnesses & spatial actions, external agent pack workflows |
| [docs/knowledge-agent-instructions.md](docs/knowledge-agent-instructions.md) | Step-by-step autonomous agent protocol for authoring and verifying `docs/lantern/` knowledge |
| [docs/research.md](docs/research.md) | Prior art and literature survey behind Lantern's concept recovery and verification design |
| [AGENTS.md](AGENTS.md) | Standing rules, architecture invariants, and test commands for coding agents working on Lantern |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup, testing, style guidelines, and contribution workflow |
| [SECURITY.md](SECURITY.md) | Security boundaries, loopback bridge auth, secret redaction, and vulnerability reporting |
| [CHANGELOG.md](CHANGELOG.md) | Release history |

---

## Testing

```bash
# Run the full Python unit and integration test suite
python3 -m unittest

# Run the standalone Node.js viewer smoke test against a built page
node tests/viewer_smoke.js .lantern/site/index.html
```

---

## License

Licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE) for attribution notices.
