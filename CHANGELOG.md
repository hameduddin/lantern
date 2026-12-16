# Changelog

All notable changes to Lantern are documented in this file.

## [0.2.0] - 2026-12-15

### Added
- **Unified CLI & `.lantern/` workspace**: Everyday commands (`lantern build`, `lantern open`, `lantern update`, `lantern assist`, `lantern doctor`, `lantern config`, `lantern help`) alongside feature commands (`diff`, `trace`, `mcp`, `reviews`, `extract`) and plumbing commands.
- **12 language backends (pure Python stdlib for all non-C/C++ languages)**: C, C++ (`libclang` and `scip-clang`), Python, TypeScript, JavaScript, Rust (with Cargo workspace resolver), Go (with `go.mod` resolver), Java (Maven/Gradle), Swift (`Package.swift`), and structured config indexing for TOML, JSON/JSONC, and YAML with automatic secret redaction.
- **Layered knowledge pipeline (Levels 0-4)**: Deterministic Level 0 baseline, LLM-enriched architecture/file/symbol/walkthrough generation (`--level 1..4`), scoping (`--only`), incremental `--update`, and optional `--plain` prose pass with SHA-256 response caching.
- **Unified LLM provider system**: Supports `claude`, `codex`, `gemini-cli`, `opencode`, `agy`, `ollama`, `lmstudio`, `openrouter`, `anthropic`, `openai`, `gemini`, `deepseek`, custom OpenAI-compatible URLs, and `cmd:` shell adapters with global `~/.config/lantern/config.toml` and repo `lantern.toml` precedence.
- **Chunked offline static viewer**: Default `.lantern/site/` JSONP chunked output (works over `file://` and static HTTPS hosts like GitHub Pages) plus `--single-file` mode. Includes Concepts, Architecture (Layers/Matrix/Focus), Files (Tree/Diagram), Index, Docs, Tours, Stats, Reviews, Trace, and Diff views, Panes & Canvas layouts, client-side CFGs, build-time LaTeX-to-SVG equations, and sticky-note review pins.
- **Live AI Assistant (`lantern assist`) & Read-Only MCP Server (`lantern mcp`)**: Loopback authenticated HTTP/SSE bridge with 5-tier context builder, local harnesses (`claude`, ACP, `opencode`, OpenAI-compatible), 5 spatial viewer actions, and 9 read-only MCP tools + 3 resources.
- **Structural Diff & Trace**: Multi-hop blast radius and shortest path explorer (`lantern trace`), plus commit/DB structural diff with CI architectural layer-break gating (`lantern diff --fail-on-layer-break`).
- **Apache License 2.0 & NOTICE** plus comprehensive human and AI-agent documentation (`docs/architecture.md`, `docs/implementation.md`, `docs/cli-and-config.md`, `docs/agents.md`, `AGENTS.md`).
