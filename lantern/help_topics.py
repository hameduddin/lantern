"""Built-in man-style help topics and roff manual generator for Lantern CLI."""

from __future__ import annotations

from lantern import __version__
from lantern.llm_config import PROVIDERS, user_config_path

TOPICS = ("llm", "config", "levels", "plumbing", "all")


def topic_llm() -> str:
    lines = [
        "LANTERN LLM CONFIGURATION & PROVIDERS",
        "=====================================",
        "",
        "Lantern uses one unified --llm <spec> format across build, update, generate, plain, and assist.",
        "",
        "Precedence (highest to lowest):",
        "  1. CLI flag:        --llm <spec>  (or legacy --backend)",
        "  2. Environment:     LANTERN_LLM=<spec>",
        "  3. Repo config:     <repo>/lantern.toml  [llm] section",
        f"  4. User config:     {user_config_path()}  [llm] section",
        "  5. Auto-detection:  installed CLI -> running local server -> cloud API key",
        "",
        "Syntax examples:",
        "  --llm auto                           Auto-pick the best available backend",
        "  --llm none                           Strictly offline, deterministic Level 0 only",
        "  --llm claude                         Claude Code CLI subscription (sonnet / haiku)",
        "  --llm claude:opus                    Claude Code CLI with explicit model",
        "  --llm codex                          Codex CLI subscription",
        "  --llm gemini-cli                     Gemini CLI",
        "  --llm opencode                       OpenCode CLI / local server",
        "  --llm ollama                         Auto-pick first loaded Ollama model on 127.0.0.1:11434",
        "  --llm ollama:qwen2.5-coder:14b       Explicit Ollama model (extra colons preserved)",
        "  --llm lmstudio:model-name            LM Studio local server on 127.0.0.1:1234",
        "  --llm openrouter                     OpenRouter API (OPENROUTER_API_KEY, default openrouter/free)",
        "  --llm openrouter:anthropic/claude-sonnet-4",
        "  --llm anthropic:claude-sonnet-4-5    Anthropic API (ANTHROPIC_API_KEY)",
        "  --llm openai:gpt-4.1                 OpenAI API (OPENAI_API_KEY)",
        "  --llm gemini:gemini-2.5-pro          Gemini API (GEMINI_API_KEY)",
        "  --llm deepseek                       DeepSeek API (DEEPSEEK_API_KEY)",
        "  --llm http://127.0.0.1:8080/v1@my-model  Any OpenAI-compatible HTTP endpoint",
        "  --llm 'cmd:my-script --flag'         Custom shell adapter (JSON stdin -> JSON stdout)",
        "",
        "Split-tier models (high-reasoning architecture pass vs fast bulk file pass):",
        "  lantern build . --level 2 --llm claude:sonnet --llm-fast claude:haiku",
        "  lantern build . --level 2 --llm openrouter:anthropic/claude-sonnet-4 --llm-fast openrouter:openrouter/free",
        "",
        "Supported providers:",
    ]
    for p in PROVIDERS:
        extra = []
        if p.binary:
            extra.append(f"CLI: {p.binary}")
        if p.base_url:
            extra.append(f"URL: {p.base_url}")
        if p.api_key_env:
            extra.append(f"env: {p.api_key_env}")
        if p.default_high:
            extra.append(f"default: {p.default_high}")
        lines.append(f"  {p.id:<12s} ({p.category:<5s})  {p.label:<28s}  {', '.join(extra)}")
    lines += [
        "",
        "Run 'lantern doctor' to see which providers are currently available on this machine.",
    ]
    return "\n".join(lines)


def topic_config() -> str:
    return f"""LANTERN CONFIGURATION FILES
===========================

Lantern reads two TOML configuration files:
  1. User-global: {user_config_path()}   (override path with LANTERN_CONFIG or XDG_CONFIG_HOME)
  2. Per-repo:    <repo>/lantern.toml   (or <repo>/docs/lantern/lantern.toml, or --config <file>)

Create starter files with:
  lantern config --init           Create <repo>/lantern.toml (auto-detects repo languages)
  lantern config --init-global    Create {user_config_path()}
  lantern config                  Print effective merged configuration

Sections in lantern.toml:
  [project]       name = "myproject"
  [index]         languages = ["python", "go", "rust", "java", "swift", "cpp", "c", "typescript", "javascript", "toml", "json", "yaml"]
                  indexer = "auto" | "scip-clang" | "libclang"
                  compdb = "build/compile_commands.json"
                  jobs = 0
  [paths]         exclude = ["..."], include = ["..."], keep_default_exclude = true
  [modules]       depth = 2   (or [[modules]] name = "...", paths = ["..."])
  [llm]           default = "claude:sonnet", fast = "claude:haiku", workers = 4, timeout = 240,
                  base_url = "...", api_key_env = "..."
  [build]         default_level = 2, single_file = false
  [math]          code_tag = "IM", pdf = "notes.pdf", ...
  [prepare]       digest_tokens = 20000, ...
  [generate]      batch_files = 8, batch_tokens = 14000, ...
  [conventions]   libraries, check_calls, log_calls, comments, comment_labels
  [plugin]        module = "my_plugin"

Workspace layout (default <repo>/.lantern/, override with --work or LANTERN_WORK):
  .lantern/index.sqlite      Code index database
  .lantern/pkg/              Prepared structural digest and skeleton
  .lantern/llm-cache/        Cached LLM responses (saves tokens across rebuilds)
  .lantern/lantern.sqlite    Knowledge database (including preserved review_notes)
  .lantern/site/             Built offline chunked HTML viewer + sidecar exports/
"""


def topic_levels() -> str:
    return """LANTERN EXPLORATION LEVELS & COST CONTROL
=========================================

Level   Scope                        What gets generated
-----   ---------------------------  -------------------------------------------------------
  0     Structure only (no LLM)      Instant deterministic concepts, layers, file notes,
                                     and extracted doc comments. Zero tokens, zero cost.
  1     Architecture map             O(1) LLM calls: project summary, concept tree, data
                                     flows, architectural layers, folders, and glossary.
  2     + File summaries (default)   Everything in Level 1 plus plain explanations for every
                                     file in scope. Best balance of depth and cost.
  3     + Symbol docs                Everything in Level 1 plus file notes and public
                                     function/type symbol explanations.
  4     + Line regions               Everything in Level 3 plus fine-grained walkthrough
                                     notes across long functions.

Preview call counts and estimated tokens BEFORE spending anything:
  lantern build . --estimate
  lantern build . --estimate --json

Scope and incremental flags:
  --only core | top:10% | concept:<id> | layer:<id> | src/**
  --plain               Run a plain-English rewrite pass over generated prose
  lantern update .      Incremental rebuild: re-anchors moved lines and regenerates only stale items
"""


def topic_plumbing() -> str:
    return """LANTERN PLUMBING COMMANDS (LOW-LEVEL PIPELINE)
==============================================

Everyday commands (build, update, open, assist) orchestrate the six stages below automatically.
Power users and CI scripts can invoke any individual stage directly:

  1. lantern index <repo> --db <index.sqlite>
       Parse source files and build the SQLite code index.
  2. lantern prepare <repo> --out <pkg_dir> [--index <index.sqlite>] [--since <old_pkg>]
       Build structural skeleton, dependency graph, entry points, and evidence digest.
  3. lantern generate <pkg_dir> --knowledge <kdir> --level <0..4> [--llm <spec>]
       Run deterministic or LLM knowledge generation into JSON files under <kdir>.
  4. lantern fill-regions --knowledge <kdir> --index <index.sqlite> --repo <repo>
       Fill uncovered non-blank source lines with deterministic auto regions.
     lantern plain <kdir> [--llm <spec>]
       Optional plain-English rewrite pass over knowledge prose.
  5. lantern build-db --index <index.sqlite> --knowledge <kdir> --out <lantern.sqlite> [--reviews <file>]
       Merge index, knowledge files, math notes, project docs, stats, and review notes into SQLite.
  6. lantern build --db <lantern.sqlite> --dir <site_dir>   (or --out <page.html>)
       Lay out Graphviz diagrams, render math, and emit the offline HTML viewer + exports.

Additional low-level utilities:
  lantern packs        Build context packs for manual/external agent workflows
  lantern checks       Run fixed quality checks on a prepared package
  lantern check        Validate knowledge files against index and math anchors
  lantern reanchor     Shift region line ranges and refresh hashes after code edits
  lantern stamp        Write missing content sha256 hashes onto written notes
  lantern info         Print table counts for an index or knowledge database
  lantern serve        Serve the legacy index viewer over HTTP
  lantern run          Legacy alias for the full 6-step pipeline

Run 'lantern <command> --help' for all options of any command.
"""


def render_topic(topic: str) -> str:
    t = (topic or "").strip().lower()
    if t == "llm":
        return topic_llm()
    if t == "config":
        return topic_config()
    if t == "levels":
        return topic_levels()
    if t == "plumbing":
        return topic_plumbing()
    if t == "all":
        return f"{topic_levels()}\n\n{topic_llm()}\n\n{topic_config()}\n\n{topic_plumbing()}"
    raise ValueError(f"unknown help topic: {topic!r}")


def render_man_page() -> str:
    """Emit a standard roff man(1) page (`lantern help --man | man -l -`)."""
    providers_roff = "\n".join(
        f".TP\n.B {p.id}\n{p.label} ({p.category})." for p in PROVIDERS
    )
    return f""".TH LANTERN 1 "2026" "Lantern {__version__}" "User Commands"
.SH NAME
lantern \\- index a codebase into SQLite and explore it in an offline interactive viewer
.SH SYNOPSIS
.B lantern
.I command
.RI [ options ]
.SH DESCRIPTION
Lantern indexes a repository, generates layered architectural and code explanations
(deterministically at level 0 or with an LLM at levels 1\\-4), and builds an offline
HTML viewer with diagrams, cross-references, project statistics, documentation, review notes,
and an optional live AI assistant.
.SH EVERYDAY COMMANDS
.TP
.B lantern build [path]
Build the Lantern viewer into .lantern/site/ (chunked offline build with sidecar exports).
Without --level in an interactive terminal, computes exact call and token estimates for
levels 0\\-4 and prompts you to choose. With --db <file>, runs the low-level HTML build only.
.TP
.B lantern open [path]
Open the built viewer in your browser (pass --assist to launch with the live assistant).
.TP
.B lantern assist [path]
Start the local Live Assistant bridge and serve the built viewer with pairing enabled.
.TP
.B lantern update [path]
Incrementally re-index, re-anchor shifted regions, regenerate stale notes, and rebuild
while preserving review notes.
.TP
.B lantern doctor [path]
Check installed tools (Graphviz, LaTeX, indexers) and probe all available LLM backends.
.TP
.B lantern config [path]
Show effective merged configuration, or write starter files with --init / --init-global.
.TP
.B lantern help [topic|command]
Read built-in manuals for llm, config, levels, plumbing, all, or any subcommand.
.SH FEATURE COMMANDS
.TP
.B lantern diff [revA] [revB]
Compare two commits or databases (files, symbols, file dependencies, layer breaks,
and affected knowledge/review notes). Pass --markdown for PR summaries,
--fail-on-layer-break for CI gating (exit code 2), or --build to embed into #diff.
.TP
.B lantern trace <target> [dst]
Compute multi-hop upstream blast radius (impact) or shortest dependency/call paths
between two files or symbols directly from the SQLite index.
.TP
.B lantern mcp [path]
Run a read-only Model Context Protocol (MCP) JSON-RPC stdio server exposing
Lantern's architecture map, symbol index, code search, trace, and diff tools.
.TP
.B lantern reviews export|import --db <db> --file <json>
Export or merge reader review notes and flags.
.TP
.B lantern extract <page.html> <outdir>
Extract embedded or sidecar database/codebase archives and verify SHA-256 manifests.
.SH LLM PROVIDERS
Pass --llm <provider[:model]>, set LANTERN_LLM, or configure [llm] in lantern.toml
or {user_config_path()}.
{providers_roff}
.SH PLUMBING COMMANDS
index, prepare, packs, checks, generate, plain, fill-regions, build-db, reanchor, stamp, check, info, serve, run.
Run "lantern --help-all" or "lantern help plumbing" for details.
"""
