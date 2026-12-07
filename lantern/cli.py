"""Lantern CLI: clean everyday commands, feature domains, and full low-level plumbing."""

from __future__ import annotations

import argparse
import json
import os
import sys

_LLM_BACKEND_CHOICES = [
    "auto", "none",
    "claude", "claude-cli", "codex", "codex-cli", "gemini-cli", "agy", "agy-cli", "opencode",
    "ollama", "lmstudio",
    "openrouter", "anthropic", "anthropic-api", "openai", "openai-compat", "gemini", "gemini-api", "deepseek",
    "cmd",
]

_MAIN_HELP = """usage: lantern <command> [options]

Index a codebase into SQLite and explore it in an offline interactive HTML viewer.

Everyday commands:
  build [path]      Index, explain, and build the viewer into .lantern/site/
  open [path]       Open the built viewer in your browser (--assist for live AI)
  assist [path]     Start the local Live Assistant bridge and serve the viewer
  update [path]     Incrementally refresh stale notes after code changes
  doctor [path]     Check installed tools and detect available LLM backends
  config [path]     Show effective settings or initialize lantern.toml
  help [topic]      Read manuals: llm, config, levels, plumbing, all (or any command)

Feature commands:
  diff [A] [B]      Compare two commits or DBs (files, symbols, edges, layer breaks)
  trace <A> [B]     Multi-hop blast radius (impact) or shortest call/dependency path
  mcp [path]        Run read-only Model Context Protocol (MCP) server over stdio
  reviews           Export or import reader review notes and flags
  extract           Extract embedded or sidecar archives from a built page

Quick start:
  lantern build .                 Interactive depth + token estimate -> .lantern/site/
  lantern build . --level 0       Instant, free deterministic map (no LLM)
  lantern build . --level 2       Architecture + every file explained (auto-picks LLM)
  lantern build . --estimate      Show call and token estimates for levels 0-4
  lantern open .                  Open the viewer in your browser
  lantern doctor                  See which LLMs and tools are ready on this machine

Run 'lantern --help-all' to list all low-level plumbing commands,
or 'lantern <command> --help' for all options of a command.
"""

_PLUMBING_HELP = """Low-level plumbing commands (full control for scripts and CI):
  index             Index source files into an index SQLite database
  prepare           Build the structural skeleton and evidence package
  generate          Generate knowledge JSON files at level 0..4
  fill-regions      Fill uncovered source lines with deterministic auto regions
  plain             Rewrite knowledge prose in plain English using an LLM
  build-db          Merge index, knowledge, math, docs, stats, and reviews into SQLite
  build --db ...    Render the offline HTML viewer from an existing knowledge database
  packs             Write context packs for external agent workflows
  checks            Run fixed quality checks on a prepared package
  check             Validate knowledge files against an index and math anchors
  reanchor          Shift region line ranges and refresh hashes after line moves
  stamp             Write missing content sha256 hashes onto written notes
  info              Print table counts for an index or knowledge database
  serve             Serve the legacy index viewer over HTTP
  run               Legacy alias for the full 6-stage pipeline
"""


def _add_common_llm_args(grp, *, include_fast: bool = True, default_backend: str | None = None):
    grp.add_argument(
        "--llm",
        help="LLM spec: auto, none, <provider>[:<model>] (e.g. claude:sonnet, ollama:qwen2.5-coder:14b, "
             "openrouter), http(s)://url[@model], or cmd:<command> (see 'lantern help llm')",
    )
    if include_fast:
        grp.add_argument("--llm-fast", help="optional faster/cheaper model for bulk file passes")
    grp.add_argument(
        "--backend", choices=_LLM_BACKEND_CHOICES, default=default_backend,
        help="legacy alias for --llm provider name",
    )
    grp.add_argument("--model-high", help="explicit model for Level 1 architecture queries")
    grp.add_argument("--model-fast", help="explicit model for Levels 2-4 batch queries")
    grp.add_argument("--backend-cmd", dest="backend_cmd", help="shell command for --backend cmd")
    grp.add_argument("--base-url", help="base URL for OpenAI-compatible HTTP endpoints")
    grp.add_argument("--api-key-env", help="environment variable holding the API key")


def _build_parser() -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    ap = argparse.ArgumentParser(
        prog="lantern",
        add_help=False,
        description="Index a codebase into SQLite and explore it in an offline HTML viewer.",
    )
    ap.add_argument("-h", "--help", action="store_true", dest="show_help")
    ap.add_argument("--help-all", action="store_true", dest="show_help_all")
    ap.add_argument("-V", "--version", action="store_true", dest="show_version")
    sub = ap.add_subparsers(dest="cmd", metavar="<command>")
    parsers: dict[str, argparse.ArgumentParser] = {}

    def add_cmd(name: str, desc: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, description=desc)
        parsers[name] = p
        return p

    # ------------------------------------------------------------------ Tier 1: Everyday commands
    p = add_cmd(
        "build",
        "Build a Lantern viewer for a repository into .lantern/site/ (or render HTML from --db <lantern.sqlite>).",
    )
    p.add_argument("path", nargs="?", default=None, help="repository path (default: current directory, omit when using --db)")
    g_com = p.add_argument_group("Common options")
    g_com.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=None,
                       help="explanation depth 0..4 (omit in a terminal to see live token estimates and choose)")
    g_com.add_argument("--estimate", "--plan", dest="estimate", action="store_true",
                       help="print exact call and token estimates for levels 0-4 and exit without calling any LLM")
    g_com.add_argument("--json", action="store_true", help="with --estimate, print the estimate as JSON")
    g_com.add_argument("-y", "--yes", action="store_true", help="skip interactive prompt and use the default level")
    g_com.add_argument("--only", help="scope selector for Levels 2-4 (e.g. core, top:10%%, stale, src/**)")
    g_com.add_argument("--plain", action="store_true", help="run a plain-English LLM rewrite pass over generated prose")
    g_com.add_argument("--update", action="store_true", help="incremental rebuild: re-anchor and refresh only stale items")
    g_com.add_argument("--diff", dest="diff_from", metavar="REV",
                       help="embed a structural commit diff from git revision REV into the built viewer (#diff)")
    g_llm = p.add_argument_group("LLM options (run 'lantern help llm' for all providers)")
    _add_common_llm_args(g_llm, include_fast=True, default_backend=None)
    g_llm.add_argument("--workers", type=int, default=None, help="parallel workers for batch LLM queries (default 4)")
    g_llm.add_argument("--skip-documented", action="store_true", help="skip symbols that already have source doc comments")
    g_out = p.add_argument_group("Output & Export options")
    g_out.add_argument("--single-file", action="store_true", help="write one self-contained HTML file (.lantern/lantern.html)")
    g_out.add_argument("--out", help="explicit single self-contained HTML file path to write")
    g_out.add_argument("--dir", dest="out_dir", help="explicit output directory for a chunked offline build")
    g_out.add_argument("--snapshot", action="store_true", help="include source files at HEAD in Export menu")
    g_out.add_argument("--snapshot-worktree", action="store_true", help="include working tree files in Export menu")
    g_out.add_argument("--snapshot-git", action="store_true", help="include a git bundle with history in Export menu")
    g_out.add_argument("--embed-db", action="store_true", help="include the knowledge database in Export menu")
    g_out.add_argument("--no-exports", action="store_true", help="skip default sidecar database/files exports on chunked builds")
    g_out.add_argument("--snapshot-max-mb", type=float, default=50, help="export size cap in MB (default 50)")
    g_out.add_argument("--keep-root", action="store_true", help="keep the local checkout absolute path in the page")
    g_adv = p.add_argument_group("Advanced / Legacy HTML-only mode")
    g_adv.add_argument("--db", help="existing knowledge database (.lantern.sqlite): run HTML-only render step")
    g_adv.add_argument("--work", help="working directory for index, cache, and DB (default: <repo>/.lantern)")
    g_adv.add_argument("--knowledge", help="knowledge directory (default: <repo>/docs/lantern if present, else <work>/knowledge)")
    g_adv.add_argument("--reviews", help="optional reviews JSON or prior .sqlite to merge into the built DB")
    g_adv.add_argument("--no-fill", action="store_true", help="skip deterministic fill-regions step")
    g_adv.add_argument("--math", help="optional LaTeX math notes directory")
    g_adv.add_argument("--compdb", help="compile_commands.json path (for C/C++ repos)")
    g_adv.add_argument("--config", help="explicit lantern.toml path")
    g_adv.add_argument("--jobs", type=int, help="parallel indexing workers")
    g_adv.add_argument("--cache", help="math render cache directory (for --db HTML-only builds)")
    g_adv.add_argument("--dot", help="Graphviz dot binary path")
    g_adv.add_argument("--texbin", default="/Library/TeX/texbin", help="directory searched first for latex and dvisvgm")
    g_adv.add_argument("--repo", help="repository path (for --db builds with --snapshot)")

    p = add_cmd("open", "Open a built Lantern viewer in your default browser.")
    p.add_argument("path", nargs="?", default=".", help="repo, built site dir, or HTML file (default: .)")
    p.add_argument("--work", help="custom workspace directory (default: <repo>/.lantern)")
    p.add_argument("--assist", action="store_true", help="launch via local Live Assistant server")
    p.add_argument("--llm", help="LLM spec when used with --assist")
    p.add_argument("--port", type=int, default=8766, help="port when used with --assist (default 8766)")
    p.add_argument("--no-open", action="store_true", help="print URL without launching browser")

    p = add_cmd("assist", "Start the local Live Assistant bridge and serve an interactive Lantern viewer.")
    p.add_argument("path", nargs="?", default=None, help="repository path (default: . when --db is omitted)")
    g_ac = p.add_argument_group("Common options")
    g_ac.add_argument("--llm", help="LLM spec (e.g. claude, codex, ollama:qwen2.5-coder:14b, openrouter)")
    g_ac.add_argument("--model", help="optional model override")
    g_ac.add_argument("--open", action="store_true", dest="open_browser", default=None,
                      help="open the paired URL in the default browser (default on in workspace mode)")
    g_ac.add_argument("--no-open", action="store_false", dest="open_browser",
                      help="do not auto-open the browser")
    g_ac.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    g_ac.add_argument("--port", type=int, default=8766, help="bind port (default 8766)")
    g_aa = p.add_argument_group("Explicit paths & harness options")
    g_aa.add_argument("--db", help="knowledge or index SQLite database (auto-detected from .lantern/ if omitted)")
    g_aa.add_argument("--serve", help="HTML file or chunked build directory to serve with auto-paired token URL")
    g_aa.add_argument("--knowledge", help="knowledge directory to enable saving approved notes")
    g_aa.add_argument("--repo", help="repository root")
    g_aa.add_argument("--work", help="custom workspace directory (default: <repo>/.lantern)")
    g_aa.add_argument("--harness", choices=["auto", "acp", "claude", "opencode", "openai-compat"], default="auto",
                      help="explicit local assistant harness (default auto)")
    g_aa.add_argument("--agent", help="explicit ACP agent command string, e.g. 'gemini --acp' or 'codex --acp'")

    p = add_cmd("update", "Incrementally re-index, re-anchor shifted regions, refresh stale notes, and rebuild.")
    p.add_argument("path", nargs="?", default=".", help="repository path (default: .)")
    p.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=None,
                   help="explanation depth 0..4 (omit in a terminal to choose)")
    p.add_argument("--estimate", "--plan", dest="estimate", action="store_true",
                   help="print stale-refresh call/token estimates and exit")
    p.add_argument("--json", action="store_true", help="with --estimate, print JSON")
    p.add_argument("-y", "--yes", action="store_true", help="skip interactive prompt")
    p.add_argument("--only", help="scope selector (default: stale items)")
    p.add_argument("--plain", action="store_true", help="run plain-English rewrite pass")
    p.add_argument("--diff", dest="diff_from", metavar="REV",
                   help="compare against git revision REV instead of the previous build")
    _add_common_llm_args(p.add_argument_group("LLM options"), include_fast=True, default_backend=None)
    p.add_argument("--workers", type=int, default=None, help="parallel LLM workers (default 4)")
    p.add_argument("--work", help="custom workspace directory (default: <repo>/.lantern)")
    p.add_argument("--knowledge", help="knowledge directory override")
    p.add_argument("--single-file", action="store_true", help="write single HTML file")
    p.add_argument("--out", help="explicit single HTML output path")
    p.add_argument("--dir", dest="out_dir", help="explicit chunked output directory")
    p.add_argument("--no-exports", action="store_true", help="skip default sidecar exports")
    p.add_argument("--compdb", help="compile_commands.json path")
    p.add_argument("--config", help="explicit lantern.toml path")
    p.add_argument("--jobs", type=int, help="parallel indexing workers")
    p.add_argument("--dot", help="Graphviz dot binary")

    p = add_cmd("doctor", "Check installed tools (Graphviz, LaTeX, indexers) and probe available LLMs.")
    p.add_argument("path", nargs="?", default=".", help="repository path to inspect (default: .)")
    p.add_argument("--offline", action="store_true", help="skip localhost network probes (Ollama/LM Studio/OpenCode)")
    p.add_argument("--json", action="store_true", help="print report as JSON")

    p = add_cmd("config", "Show effective merged Lantern configuration or write starter TOML files.")
    p.add_argument("path", nargs="?", default=".", help="repository path (default: .)")
    p.add_argument("--init", action="store_true", help="write a starter <repo>/lantern.toml")
    p.add_argument("--init-global", action="store_true", help="write a starter ~/.config/lantern/config.toml")
    p.add_argument("--force", action="store_true", help="overwrite existing config file with --init / --init-global")
    p.add_argument("--json", action="store_true", help="print effective config as JSON")

    p = add_cmd("help", "Read built-in manuals for llm, config, levels, plumbing, all, or any command.")
    p.add_argument("topic", nargs="?", default=None, help="topic (llm, config, levels, plumbing, all) or command name")
    p.add_argument("--man", action="store_true", help="emit roff man(1) page to stdout")

    # ------------------------------------------------------------------ Tier 2: Feature domains
    p = add_cmd("diff", "Compare two commits or databases (files, symbols, edges, layer breaks, reviews).")
    p.add_argument("rev_a", nargs="?", default=None, help="base git revision, A..B range, or commit hash")
    p.add_argument("rev_b", nargs="?", default=None, help="target git revision (default: current index or HEAD)")
    p.add_argument("--repo", default=".", help="repository path (default: .)")
    p.add_argument("--work", help="custom workspace directory (default: <repo>/.lantern)")
    p.add_argument("--db", help="index SQLite DB holding commits to compare")
    p.add_argument("--from-db", dest="from_db", help="explicit base SQLite database")
    p.add_argument("--to-db", dest="to_db", help="explicit target SQLite database")
    p.add_argument("--kdb", help="knowledge database for layer breaks, staleness, and reviews")
    p.add_argument("--config", help="explicit lantern.toml path")
    p.add_argument("--compdb", help="compile_commands.json path (for C/C++ repos)")
    p.add_argument("--jobs", type=int, help="parallel indexing workers")
    p.add_argument("--json", action="store_true", help="print full diff payload as JSON")
    p.add_argument("--markdown", "--md", dest="markdown", action="store_true",
                   help="print a GitHub/GitLab-ready Markdown PR architecture summary")
    p.add_argument("--out", dest="out_file", help="write diff report (text, JSON, or Markdown) to a file")
    p.add_argument("--max-items", type=int, default=None, help="maximum rows per section in text/Markdown output")
    p.add_argument("--stat", action="store_true", help="print compact counts only (skip patch generation)")
    p.add_argument("--fail-on-layer-break", action="store_true",
                   help="CI gate: exit with status 2 if the diff introduces any new layer break")
    p.add_argument("--build", action="store_true", help="embed diff into lantern.sqlite and rebuild the viewer")
    p.add_argument("--force", action="store_true", help="with --build, embed even if target commit differs from lantern.sqlite")
    p.add_argument("--open", dest="open_browser", action="store_true", help="with --build, open the viewer directly at #diff")
    p.add_argument("--dot", help="Graphviz dot binary (used with --build)")

    p = add_cmd("trace", "Compute multi-hop blast radius (impact) or shortest dependency/call paths.")
    p.add_argument("target", help="file path, symbol name, #f/<path>, or #s/<id>")
    p.add_argument("dst", nargs="?", default=None, help="optional destination target to find shortest paths from target -> dst")
    p.add_argument("--repo", default=".", help="repository path (default: .)")
    p.add_argument("--work", help="custom workspace directory (default: <repo>/.lantern)")
    p.add_argument("--db", help="SQLite DB (default: .lantern/lantern.sqlite or .lantern/index.sqlite)")
    p.add_argument("--kind", choices=["auto", "file", "symbol"], default="auto", help="target kind (default: auto)")
    p.add_argument("--direction", choices=["callers", "callees", "both"], default="callers",
                   help="impact traversal direction: callers (upstream blast radius), callees (downstream), or both")
    p.add_argument("--downstream", action="store_true", help="shortcut for --direction callees")
    p.add_argument("--depth", type=int, default=None, help="max hop depth (default: 3 for impact, 6 for paths)")
    p.add_argument("--max-nodes", type=int, default=200, help="cap reached nodes in impact mode (default: 200)")
    p.add_argument("--max-paths", type=int, default=5, help="max shortest paths to return (default: 5)")
    p.add_argument("--json", action="store_true", help="print result as JSON")

    p = add_cmd("mcp", "Start a read-only Model Context Protocol (MCP) stdio server for external coding agents.")
    p.add_argument("path", nargs="?", default=None, help="repository path (default: . when --db is omitted)")
    p.add_argument("--work", help="custom workspace directory (default: <repo>/.lantern)")
    p.add_argument("--db", help="explicit SQLite DB (default: .lantern/lantern.sqlite or .lantern/index.sqlite)")
    p.add_argument("--print-config", action="store_true",
                   help="print a ready-to-paste mcpServers JSON snippet for MCP clients and exit")

    p = add_cmd("reviews", "Export or import reader review notes and flags on a knowledge database.")
    p.add_argument("action", choices=["export", "import"], help="export to JSON or import/merge from JSON or another DB")
    p.add_argument("--db", help="knowledge database (default: .lantern/lantern.sqlite in current repo)")
    p.add_argument("--file", required=True, help="reviews JSON file (or source .sqlite for import)")
    p.add_argument("--include-deleted", action="store_true", help="include deleted tombstones when exporting")

    p = add_cmd("extract", "Write out embedded or sidecar exports from a built page and verify manifests.")
    p.add_argument("page", help="HTML page from lantern build")
    p.add_argument("outdir", help="directory to write to")
    p.add_argument("--force", action="store_true", help="write into a non-empty directory")

    # ------------------------------------------------------------------ Tier 3: Plumbing commands
    p = add_cmd("index", "Index a repository into SQLite.")
    p.add_argument("repo", help="repository root")
    p.add_argument("--compdb", help="compile_commands.json (overrides lantern.toml)")
    p.add_argument("--db", default="lantern.sqlite", help="SQLite file to write (default lantern.sqlite)")
    p.add_argument("--config", help="lantern.toml to use instead of <repo>/lantern.toml")
    p.add_argument("--jobs", type=int, default=0, help="parallel parse workers (default: cpu count)")
    p.add_argument("--indexer", choices=["auto", "scip-clang", "libclang"], help="override index.indexer")

    p = add_cmd("prepare", "Write the knowledge agent's input package (index, skeleton, docs, history).")
    p.add_argument("repo", help="repository root")
    p.add_argument("--config", help="lantern.toml to use instead of <repo>/lantern.toml")
    p.add_argument("--out", required=True, help="package directory to write")
    p.add_argument("--since", help="an earlier package: list what is stale and the steps to rerun")
    p.add_argument("--index", help="index database to reuse when it holds HEAD with current files")

    p = add_cmd("packs", "Write phase 2 context packs into a prepared package.")
    p.add_argument("package", help="package directory (lantern prepare)")
    p.add_argument("--knowledge", help="knowledge directory")
    p.add_argument("--style", help="style card Markdown path")
    p.add_argument("--pack-tokens", type=int, required=True, help="pack size in tokens")
    p.add_argument("--pilot", action="store_true", help="pilot packs for --files")
    p.add_argument("--files", help="comma-separated paths, or @file")
    p.add_argument("--batch-files", type=int, default=20, help="files per batch (default 20)")

    p = add_cmd("checks", "Run a fixed check on a prepared package; prints JSON, exit 1 on failure.")
    p.add_argument("package", help="package directory (lantern prepare)")
    p.add_argument("name", choices=["concepts", "roundtrip-sample", "roundtrip-score", "coverage", "crosscheck",
                                    "audit-sample", "audit-score", "questions", "questions-score"])
    p.add_argument("--knowledge", help="knowledge directory")
    p.add_argument("--findings", help="JSON list of miss ids")
    p.add_argument("--added-edges", help="JSON rows {from, to}")
    p.add_argument("--sections", help="JSON rows {doc, anchor, kind, no_code}")
    p.add_argument("--seed", type=int, default=1, help="random seed (default 1)")
    p.add_argument("--dir", help="roundtrip-sample output directory")
    p.add_argument("--goldfish-files", type=int, default=50, help="files per goldfish batch (default 50)")
    p.add_argument("--key", help="roundtrip-score key.json")
    p.add_argument("--answers", help="roundtrip-score answers JSON path(s)")
    p.add_argument("--only", help="coverage file filter")
    p.add_argument("--verified", help="audit-sample verified notes JSON")
    p.add_argument("--verdicts", help="audit-score verdicts JSON")
    p.add_argument("--sample", help="audit-score sample JSON")
    p.add_argument("--claims", help="audit-score claims JSON")
    p.add_argument("--inputs", help="questions inputs JSON")
    p.add_argument("--questions", help="questions-score result JSON")
    p.add_argument("--out", help="write JSON result to file instead of stdout")

    p = add_cmd("generate", "Deterministically generate knowledge files at exploration level 0..4.")
    p.add_argument("package", help="package directory from lantern prepare")
    p.add_argument("--knowledge", required=True, help="knowledge directory to write")
    p.add_argument("--repo", help="repository root (default: recorded in package MANIFEST.json)")
    p.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=1,
                   help="exploration depth 0..4 (default 1)")
    p.add_argument("--only", help="scope selector: all, core, stale, top:N%%, top:N, concept:<id>, layer:<id>, or globs")
    _add_common_llm_args(p.add_argument_group("LLM options"), include_fast=True, default_backend="claude-cli")
    p.add_argument("--cache", help="cache directory for LLM responses")
    p.add_argument("--skip-documented", action="store_true", help="skip symbols that already have source doc comments")
    p.add_argument("--audit", type=int, default=0, help="after generation, audit up to N notes against source")
    p.add_argument("--workers", type=int, default=1, help="parallel workers for batch queries (default 1)")
    p.add_argument("--batch-tokens", type=int, default=None, help="target input tokens per batch query")
    p.add_argument("--batch-files", type=int, default=None, help="max files per batch query")
    p.add_argument("--map-reduce-threshold", type=int, default=None, help="hierarchical Level 1 threshold")
    p.add_argument("--small-file-lines", type=int, default=None, help="small file full-text threshold")
    p.add_argument("--doc-symbol-ratio", type=float, default=None, help="documented symbol fraction threshold")
    p.add_argument("--doc-comment-ratio", type=float, default=None, help="comment-to-code ratio threshold")
    p.add_argument("--sample-base-lines", type=int, default=None, help="opaque-file sampling base lines")
    p.add_argument("--sample-sqrt-coeff", type=float, default=None, help="opaque-file sampling sqrt coefficient")
    p.add_argument("--sample-max-lines", type=int, default=None, help="opaque-file sampling ceiling")
    p.add_argument("--sample-strata", type=int, default=None, help="opaque-file interior strata count")
    p.add_argument("--no-descriptors", action="store_true", help="skip Level 1 file-descriptor stage")
    p.add_argument("--summarizer-backend", choices=_LLM_BACKEND_CHOICES, help="separate backend for file descriptors")
    p.add_argument("--summarizer-model", help="model for the file-descriptor summarizer backend")
    p.add_argument("--summarizer-base-url", help="base URL for summarizer backend")
    p.add_argument("--summarizer-api-key-env", help="API key env var for summarizer backend")
    p.add_argument("--summarizer-cmd", help="shell command for summarizer backend")
    p.add_argument("--doc-verify-lines", type=int, help="verification lines appended to documented-file packets")
    p.add_argument("--reduce-max-cards", type=int, help="max cards for flat-leaf reduce")
    p.add_argument("--reduce-batch-cards", type=int, help="max cards per Pass 2 classification batch")
    p.add_argument("--reduce-batch-tokens", type=int, help="token budget per Pass 2 classification batch")
    p.add_argument("--skeleton-max-tokens", type=int, help="input token budget for Pass 1 global skeleton")
    p.add_argument("--llm-timeout", type=int, help="per-call LLM timeout in seconds (default 240)")
    p.add_argument("--llm-max-tokens", type=int, help="max output tokens for API backends (default 8192)")
    p.add_argument("--llm-context-tokens", type=int, help="auto-scale batch budgets for small-context models")
    p.add_argument("--update", action="store_true", help="incremental update for stale items only")
    p.add_argument("--plain", action="store_true", help="run plain-English rewrite pass over generated prose")
    p.add_argument("--dry-run", action="store_true", help="print query plan and exit without calling any LLM")
    p.add_argument("--json", action="store_true", help="with --dry-run, print plan as JSON")
    p.add_argument("--config", help="lantern.toml path")

    p = add_cmd("plain", "Rewrite knowledge prose in plain English using an LLM.")
    p.add_argument("knowledge", help="knowledge directory to rewrite")
    p.add_argument("--llm", help="unified LLM spec (see 'lantern help llm')")
    p.add_argument("--backend", choices=_LLM_BACKEND_CHOICES, default="claude-cli", help="LLM backend")
    p.add_argument("--model", help="model override (defaults to backend's fast model)")
    p.add_argument("--backend-cmd", dest="backend_cmd", help="shell command for --backend cmd")
    p.add_argument("--base-url", help="base URL for OpenAI-compatible HTTP endpoints")
    p.add_argument("--api-key-env", help="API key env var")
    p.add_argument("--cache", help="cache directory for LLM responses")
    p.add_argument("--workers", type=int, default=4, help="parallel workers (default 4)")
    p.add_argument("--only", help="category or file-glob filter")
    p.add_argument("--batch-tokens", type=int, default=8000, help="target input tokens per batch (default 8000)")
    p.add_argument("--llm-timeout", type=int, default=240, help="per-call timeout in seconds (default 240)")
    p.add_argument("--dry-run", action="store_true", help="print rewrite plan and exit without calling any LLM")
    p.add_argument("--json", action="store_true", help="with --dry-run, print rewrite summary as JSON")
    p.add_argument("--config", help="lantern.toml path")

    p = add_cmd("serve", "Serve the legacy web page for an index.")
    p.add_argument("--db", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--commit", help="commit hash prefix (default: latest indexed)")

    p = add_cmd("build-db", "Merge index database, knowledge files, math notes, docs, stats, and reviews into SQLite.")
    p.add_argument("--index", required=True, help="index database (lantern index)")
    p.add_argument("--knowledge", required=True, help="knowledge directory (<repo>/docs/lantern)")
    p.add_argument("--math", help="directory with LaTeX notes")
    p.add_argument("--pdf", help="notes PDF path")
    p.add_argument("--out", required=True, help="knowledge database to write")
    p.add_argument("--commit", help="commit hash prefix")
    p.add_argument("--config", help="lantern.toml path")
    p.add_argument("--reviews", help="optional reviews JSON or prior .lantern.sqlite to carry forward")

    p = add_cmd("reanchor", "Move regions and refresh hashes after line shifts.")
    p.add_argument("--knowledge", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--index", help="index database of the current code")
    p.add_argument("--rev", action="append", default=[], help="git revision holding old text")
    p.add_argument("--dry-run", action="store_true")

    p = add_cmd("stamp", "Write missing content sha256 hashes onto written notes.")
    p.add_argument("--knowledge", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--index", required=True)
    p.add_argument("--dry-run", action="store_true")

    p = add_cmd("check", "Validate knowledge files against an index and math anchors.")
    p.add_argument("--knowledge", required=True)
    p.add_argument("--index", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--math", help="directory with anchors.tsv")
    p.add_argument("--config", help="lantern.toml path")

    p = add_cmd("fill-regions", "Give every uncovered line of every indexed file an auto region.")
    p.add_argument("--knowledge", required=True)
    p.add_argument("--index", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--config", help="lantern.toml path")

    p = add_cmd("info", "Print counts for an index or knowledge database.")
    p.add_argument("--db", required=True)

    p = add_cmd("run", "Legacy alias for the 6-stage pipeline (index -> prepare -> generate -> fill -> build-db -> build).")
    p.add_argument("repo", help="repository root")
    p.add_argument("--out", help="single self-contained HTML file to write")
    p.add_argument("--dir", dest="out_dir", help="output directory for a chunked offline build")
    p.add_argument("--knowledge", help="knowledge directory (default: <work>/knowledge)")
    p.add_argument("--work", help="working directory (default: .lantern-work next to --out/--dir)")
    p.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=1, help="generation depth 0..4 (default 1)")
    p.add_argument("--only", help="scope selector for Levels 2-4")
    p.add_argument("--update", action="store_true", help="incremental update")
    _add_common_llm_args(p.add_argument_group("LLM options"), include_fast=True, default_backend="claude-cli")
    p.add_argument("--workers", type=int, default=4, help="parallel workers (default 4)")
    p.add_argument("--skip-documented", action="store_true")
    p.add_argument("--plain", action="store_true")
    p.add_argument("--no-fill", action="store_true")
    p.add_argument("--embed-db", action="store_true")
    p.add_argument("--snapshot", action="store_true")
    p.add_argument("--snapshot-worktree", action="store_true")
    p.add_argument("--no-exports", action="store_true")
    p.add_argument("--snapshot-max-mb", type=float, default=50)
    p.add_argument("--math", help="optional LaTeX math notes directory")
    p.add_argument("--compdb", help="compile_commands.json path")
    p.add_argument("--config", help="lantern.toml path")
    p.add_argument("--jobs", type=int)
    p.add_argument("--dot", help="Graphviz dot binary")

    return ap, parsers


def main(argv=None):
    ap, parsers = _build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if not raw_argv or raw_argv[0] in ("-h", "--help"):
        print(_MAIN_HELP, end="")
        return 0
    if raw_argv[0] == "--help-all":
        print(_MAIN_HELP + "\n" + _PLUMBING_HELP, end="")
        return 0
    if raw_argv[0] in ("-V", "--version"):
        from lantern import __version__

        print(f"lantern {__version__}")
        return 0

    a = ap.parse_args(raw_argv)
    if a.show_help_all:
        print(_MAIN_HELP + "\n" + _PLUMBING_HELP, end="")
        return 0
    if a.show_help or not a.cmd:
        print(_MAIN_HELP, end="")
        return 0
    if a.show_version:
        from lantern import __version__

        print(f"lantern {__version__}")
        return 0

    # ------------------------------------------------------------------ Tier 1 handlers
    if a.cmd == "help":
        from lantern.help_topics import TOPICS, render_man_page, render_topic

        if a.man:
            print(render_man_page())
            return 0
        if not a.topic:
            print(_MAIN_HELP + "\nTopics: " + ", ".join(TOPICS))
            return 0
        if a.topic.lower() in TOPICS:
            print(render_topic(a.topic))
            return 0
        if a.topic in parsers:
            parsers[a.topic].print_help()
            return 0
        sys.exit(f"unknown help topic or command: {a.topic!r} (topics: {', '.join(TOPICS)})")

    if a.cmd == "doctor":
        from lantern.workspace import run_doctor

        return run_doctor(a.path, check_network=not a.offline, as_json=a.json)

    if a.cmd == "config":
        from lantern.config import load_config
        from lantern.llm_config import load_user_config, resolve_llm, user_config_path
        from lantern.workspace import starter_global_toml, starter_repo_toml

        if a.init_global:
            gp = user_config_path()
            if os.path.exists(gp) and not a.force:
                sys.exit(f"{gp} already exists (pass --force to overwrite)")
            os.makedirs(os.path.dirname(gp), exist_ok=True)
            with open(gp, "w", encoding="utf-8") as f:
                f.write(starter_global_toml())
            print(f"wrote {gp}")
            return 0
        if a.init:
            rp = os.path.join(os.path.abspath(a.path), "lantern.toml")
            if os.path.exists(rp) and not a.force:
                sys.exit(f"{rp} already exists (pass --force to overwrite)")
            with open(rp, "w", encoding="utf-8") as f:
                f.write(starter_repo_toml(a.path))
            print(f"wrote {rp}")
            return 0
        cfg = load_config(a.path) if os.path.isdir(a.path) else None
        gcfg = load_user_config()
        llm = resolve_llm(repo_cfg=cfg, check_network=False)
        out = {
            "global_config_path": user_config_path(),
            "global_config": gcfg,
            "repo_config_path": (cfg.source if cfg else ""),
            "repo_languages": (cfg.languages if cfg else []),
            "repo_llm": (cfg.llm if cfg else {}),
            "repo_build": (cfg.build if cfg else {}),
            "effective_llm": {"provider": llm.provider_id, "display": llm.display(), "source": llm.source},
        }
        if a.json:
            print(json.dumps(out, indent=2))
            return 0
        print(f"Global config : {out['global_config_path']} ({'present' if gcfg else 'not set'})")
        print(f"Repo config   : {out['repo_config_path'] or '(auto-detected defaults)'}")
        if cfg:
            print(f"Languages     : {', '.join(cfg.languages)}")
        print(f"Effective LLM : {llm.display()} (from {llm.source})")
        return 0

    if a.cmd == "open":
        from lantern.workspace import open_viewer

        return open_viewer(a.path, work=a.work, use_assist=a.assist, llm_spec=a.llm, port=a.port, no_open=a.no_open)

    if a.cmd == "update":
        from lantern.workspace import run_pipeline

        if a.out and a.out_dir:
            sys.exit("lantern update: pass at most one of --out or --dir")
        rc, _ = run_pipeline(
            a.path,
            work=a.work,
            knowledge=a.knowledge,
            out_file=a.out,
            out_dir=a.out_dir,
            single_file=a.single_file,
            level=a.level,
            only=a.only,
            update=True,
            estimate_only=a.estimate,
            json_output=a.json,
            yes=a.yes,
            cli_llm=a.llm,
            cli_backend=a.backend,
            cli_llm_fast=a.llm_fast,
            model_high=a.model_high,
            model_fast=a.model_fast,
            backend_cmd=a.backend_cmd,
            base_url=a.base_url,
            api_key_env=a.api_key_env,
            workers=a.workers,
            plain=a.plain,
            no_exports=a.no_exports,
            compdb=a.compdb,
            config_path=a.config,
            jobs=a.jobs,
            dot=a.dot,
            diff_from=a.diff_from,
        )
        return rc

    if a.cmd == "build":
        if a.db:
            # Legacy HTML-only mode (100% backward compatible)
            if a.path is not None:
                sys.exit("lantern build: cannot pass both a repository path and --db")
            if any(x for x in (a.level is not None, a.llm, a.backend, a.update, a.plain, a.estimate, a.diff_from)):
                sys.exit("lantern build: --db runs the HTML-only render step (omit --db to run the full pipeline)")
            from lantern.build import build, build_dir
            from lantern.export import ExportError

            if not os.path.exists(a.db):
                sys.exit(f"no such database: {a.db}")
            if bool(a.out) == bool(a.out_dir):
                sys.exit("lantern build --db: give exactly one of --out <page.html> or --dir <outdir>")
            if a.snapshot and a.snapshot_worktree:
                sys.exit("lantern build: --snapshot and --snapshot-worktree both ask for files; give one")
            kinds = [k for k, on in (("files", a.snapshot or a.snapshot_worktree), ("history", a.snapshot_git),
                                     ("database", a.embed_db)) if on]
            try:
                if a.out_dir:
                    dir_exports = () if a.no_exports else (kinds if kinds else None)
                    build_dir(a.db, a.out_dir, cache_dir=a.cache, dot=a.dot, texbin=a.texbin,
                              log=lambda m: print(m, flush=True), exports=dir_exports, repo=a.repo,
                              max_mb=a.snapshot_max_mb, worktree=a.snapshot_worktree, keep_root=a.keep_root)
                else:
                    build(a.db, a.out, cache_dir=a.cache, dot=a.dot, texbin=a.texbin,
                          log=lambda m: print(m, flush=True), exports=kinds, repo=a.repo,
                          max_mb=a.snapshot_max_mb, worktree=a.snapshot_worktree, keep_root=a.keep_root)
            except ExportError as e:
                sys.exit(f"lantern build: {e}")
            return 0

        if a.out and a.out_dir:
            sys.exit("lantern build: pass at most one of --out or --dir")
        from lantern.workspace import run_pipeline

        rc, _ = run_pipeline(
            a.path or ".",
            work=a.work,
            knowledge=a.knowledge,
            out_file=a.out,
            out_dir=a.out_dir,
            single_file=a.single_file,
            level=a.level,
            only=a.only,
            update=a.update,
            estimate_only=a.estimate,
            json_output=a.json,
            yes=a.yes,
            cli_llm=a.llm,
            cli_backend=a.backend,
            cli_llm_fast=a.llm_fast,
            model_high=a.model_high,
            model_fast=a.model_fast,
            backend_cmd=a.backend_cmd,
            base_url=a.base_url,
            api_key_env=a.api_key_env,
            workers=a.workers,
            skip_documented=a.skip_documented,
            plain=a.plain,
            no_fill=a.no_fill,
            embed_db=a.embed_db,
            snapshot=a.snapshot,
            snapshot_worktree=a.snapshot_worktree,
            snapshot_git=a.snapshot_git,
            no_exports=a.no_exports,
            snapshot_max_mb=a.snapshot_max_mb,
            keep_root=a.keep_root,
            math_dir=a.math,
            compdb=a.compdb,
            config_path=a.config,
            jobs=a.jobs,
            dot=a.dot,
            reviews_path=a.reviews,
            diff_from=a.diff_from,
        )
        return rc

    if a.cmd == "assist":
        from lantern.assist.server import run_assist_server
        from lantern.llm_config import resolve_llm
        from lantern.workspace import (
            build_assist_harness_from_llm,
            launch_assist_for_workspace,
            resolve_workspace,
        )

        if a.db:
            if not os.path.exists(a.db):
                sys.exit(f"no such database: {a.db}")
            if a.serve and not os.path.exists(a.serve):
                sys.exit(f"no such served path: {a.serve}")
            if a.knowledge and not os.path.isdir(a.knowledge):
                sys.exit(f"no such knowledge directory: {a.knowledge}")
            custom_h = None
            if a.llm and not a.agent and a.harness == "auto":
                try:
                    llm = resolve_llm(cli_llm=a.llm, model_high=a.model)
                except ValueError as e:
                    sys.exit(f"lantern assist: {e}")
                custom_h = build_assist_harness_from_llm(llm, cwd=a.repo, model_override=a.model)
            run_assist_server(
                db_path=a.db,
                serve_path=a.serve,
                knowledge_dir=a.knowledge,
                repo=a.repo,
                harness_kind=a.harness,
                agent_cmd=a.agent,
                model=a.model,
                host=a.host,
                port=a.port,
                open_browser=bool(a.open_browser) if a.open_browser is not None else False,
                log=lambda m: print(m, flush=True),
                harness=custom_h,
            )
            return 0

        ws = resolve_workspace(a.path or ".", work=a.work, knowledge=a.knowledge)
        auto_open = (
            bool(a.open_browser)
            if a.open_browser is not None
            else (sys.stdout.isatty() and not os.environ.get("SSH_CONNECTION"))
        )
        return launch_assist_for_workspace(
            ws,
            llm_spec=a.llm,
            harness_kind=a.harness,
            agent_cmd=a.agent,
            model=a.model,
            host=a.host,
            port=a.port,
            open_browser=auto_open,
        )

    # ------------------------------------------------------------------ Tier 2 handlers
    if a.cmd == "diff":
        import webbrowser
        from pathlib import Path

        from lantern.diff import (
            DiffError,
            format_diff_markdown,
            format_diff_text,
            kdb_commit_hash,
            resolve_and_compute_diff,
            write_diff_to_kdb,
        )
        from lantern.workspace import resolve_workspace

        if a.json and a.markdown:
            sys.exit("lantern diff: pass at most one of --json or --markdown")
        if a.open_browser and not a.build:
            sys.exit("lantern diff: --open requires --build")
        log_fn = (lambda m: print(m, file=sys.stderr, flush=True)) if (a.json or a.markdown) else (lambda m: print(m, flush=True))
        try:
            diff_data = resolve_and_compute_diff(
                repo=a.repo,
                rev_a=a.rev_a,
                rev_b=a.rev_b,
                db_path=a.db,
                from_db=a.from_db,
                to_db=a.to_db,
                kdb_path=a.kdb,
                work=a.work,
                config_path=a.config,
                compdb=a.compdb,
                jobs=a.jobs,
                include_patches=(not a.stat and not a.markdown) or a.build,
                log=log_fn,
            )
        except DiffError as e:
            sys.exit(f"lantern diff: {e}")

        if a.build:
            from lantern.build import build as build_html
            from lantern.build import build_dir

            ws = resolve_workspace(a.repo, work=a.work)
            eff_kdb = a.kdb or ws.kdb_path
            if not os.path.isfile(eff_kdb):
                sys.exit(f"lantern diff --build: knowledge database not found at {eff_kdb} (run 'lantern build' first)")
            kdb_sha = kdb_commit_hash(eff_kdb)
            to_sha = (diff_data.get("to") or {}).get("hash") or ""
            if kdb_sha and to_sha and kdb_sha != to_sha and not a.force:
                sys.exit(
                    f"lantern diff --build: target commit {to_sha[:12]} differs from {eff_kdb} ({kdb_sha[:12]}); "
                    f"run 'lantern update' first or pass --force to embed anyway"
                )
            write_diff_to_kdb(eff_kdb, diff_data)
            if os.path.isfile(ws.single_file_html) and not os.path.isdir(ws.site_dir):
                build_html(eff_kdb, ws.single_file_html, cache_dir=ws.math_cache_dir, dot=a.dot, log=log_fn, repo=ws.repo)
                viewer_path = ws.single_file_html
            else:
                build_dir(eff_kdb, ws.site_dir, cache_dir=ws.math_cache_dir, dot=a.dot, log=log_fn, repo=ws.repo)
                viewer_path = os.path.join(ws.site_dir, "index.html")
            if a.open_browser:
                url = Path(viewer_path).resolve().as_uri() + "#diff"
                log_fn(f"Opening {url}")
                webbrowser.open(url)

        if a.json:
            rendered = json.dumps(diff_data, indent=2, ensure_ascii=False)
        elif a.markdown:
            lim = max(1, a.max_items) if a.max_items is not None else 30
            rendered = format_diff_markdown(diff_data, stat_only=a.stat, max_items=lim)
        else:
            lim = max(1, a.max_items) if a.max_items is not None else 40
            rendered = format_diff_text(diff_data, stat_only=a.stat, max_items=lim)

        if a.out_file:
            out_dir = os.path.dirname(os.path.abspath(a.out_file))
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            with open(a.out_file, "w", encoding="utf-8") as f:
                f.write(rendered + ("" if rendered.endswith("\n") else "\n"))
            log_fn(f"wrote diff report to {a.out_file}")
        else:
            print(rendered, end="" if rendered.endswith("\n") else "\n")

        if a.fail_on_layer_break:
            n_new_breaks = int((diff_data.get("summary") or {}).get("layer_breaks_added") or 0)
            if n_new_breaks > 0:
                print(
                    f"lantern diff: CI gate failed: {n_new_breaks} new layer break"
                    f"{'s' if n_new_breaks != 1 else ''} introduced",
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            ws_check = resolve_workspace(a.repo, work=a.work)
            has_kdb = bool(a.kdb and os.path.isfile(a.kdb)) or os.path.isfile(ws_check.kdb_path)
            if not has_kdb:
                print(
                    "warning: --fail-on-layer-break ran without a knowledge database (--kdb / .lantern/lantern.sqlite); "
                    "no layer rules were evaluated",
                    file=sys.stderr,
                    flush=True,
                )
        return 0

    if a.cmd == "trace":
        from lantern.trace import (
            TraceError,
            TraceGraph,
            format_impact_text,
            format_paths_text,
        )
        from lantern.workspace import resolve_workspace

        ws = resolve_workspace(a.repo, work=a.work)
        db_path = a.db or (ws.kdb_path if os.path.isfile(ws.kdb_path) else ws.index_db)
        try:
            g = TraceGraph(db_path)
            if a.dst:
                res = g.paths(
                    a.target,
                    a.dst,
                    kind=a.kind,
                    max_depth=a.depth if a.depth is not None else 6,
                    max_paths=a.max_paths,
                )
                rendered = json.dumps(res, indent=2, ensure_ascii=False) if a.json else format_paths_text(res)
            else:
                direction = "callees" if a.downstream else a.direction
                res = g.impact(
                    a.target,
                    kind=a.kind,
                    direction=direction,
                    max_depth=a.depth if a.depth is not None else 3,
                    max_nodes=a.max_nodes,
                )
                rendered = json.dumps(res, indent=2, ensure_ascii=False) if a.json else format_impact_text(res)
        except TraceError as e:
            sys.exit(f"lantern trace: {e}")
        print(rendered)
        return 0

    if a.cmd == "mcp":
        from lantern.mcp import serve_stdio
        from lantern.workspace import resolve_workspace

        ws = resolve_workspace(a.path or ".", work=a.work)
        if a.print_config:
            cmd_args = ["mcp"]
            if a.path is not None or not a.db:
                cmd_args.append(ws.repo)
            if a.work:
                cmd_args += ["--work", os.path.abspath(a.work)]
            if a.db:
                cmd_args += ["--db", os.path.abspath(a.db)]
            cfg = {"mcpServers": {"lantern": {"command": "lantern", "args": cmd_args}}}
            print(json.dumps(cfg, indent=2))
            return 0
        db_path = a.db or (ws.kdb_path if os.path.isfile(ws.kdb_path) else ws.index_db)
        if not os.path.isfile(db_path):
            sys.exit(f"lantern mcp: database not found at {db_path} (run 'lantern build {a.path or '.'}' first)")
        # When --db points to an external DB without an explicit path, let ContextBuilder use projects.root
        eff_repo = ws.repo if (a.path is not None or not a.db) else None
        return serve_stdio(db_path, repo=eff_repo, work=ws.work if not a.db else None)

    if a.cmd == "reviews":
        import sqlite3

        from lantern import reviews as REV
        from lantern.workspace import resolve_workspace

        db_path = a.db or resolve_workspace(".").kdb_path
        if not os.path.exists(db_path):
            sys.exit(f"no such database: {db_path}")
        if a.action == "export":
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                payload = REV.export_reviews_payload(conn, include_deleted=a.include_deleted)
            finally:
                conn.close()
            with open(a.file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            print(f"exported {len(payload['reviews'])} review notes to {a.file}", flush=True)
            return 0
        incoming = REV.load_reviews_source(a.file)
        conn = sqlite3.connect(db_path)
        try:
            res = REV.merge_reviews(conn, incoming)
            conn.commit()
        finally:
            conn.close()
        print(
            f"merged reviews into {db_path}: {res['inserted']} inserted, {res['updated']} updated, {res['skipped']} skipped",
            flush=True,
        )
        return 0

    if a.cmd == "extract":
        from lantern.export import ExportError, extract

        try:
            extract(a.page, a.outdir, log=lambda m: print(m, flush=True), force=a.force)
        except ExportError as e:
            sys.exit(f"lantern extract: {e}")
        return 0

    # ------------------------------------------------------------------ Tier 3 plumbing handlers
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

        if a.pilot and not a.files:
            sys.exit("lantern packs: --pilot requires --files")
        files = None
        if a.files:
            if a.files.startswith("@"):
                with open(a.files[1:], encoding="utf-8") as f:
                    files = [x.strip() for x in f if x.strip() and not x.strip().startswith("#")]
            else:
                files = [x.strip() for x in a.files.split(",") if x.strip()]
        packs.run(a.package, knowledge=a.knowledge, style=a.style, pack_tokens=a.pack_tokens, files=files,
                  pilot=a.pilot, batch_files=a.batch_files, log=lambda m: print(m, flush=True))
        return 0

    if a.cmd == "checks":
        from lantern.prepare import checks
        from lantern.prepare.util import dumps

        need = {
            "concepts": ["knowledge"],
            "roundtrip-sample": ["knowledge", "dir"],
            "roundtrip-score": ["key", "answers"],
            "coverage": ["knowledge"],
            "crosscheck": ["knowledge"],
            "audit-sample": ["knowledge"],
            "audit-score": ["verdicts", "sample"],
            "questions": [],
            "questions-score": ["questions", "answers"],
        }[a.name]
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
        from lantern.generate.driver import run_generation
        from lantern.generate.llm import LLMError
        from lantern.llm_config import PROVIDER_BY_KEY, parse_llm_spec

        if not os.path.isdir(a.package) or not os.path.isfile(os.path.join(a.package, "MANIFEST.json")):
            sys.exit(f"lantern generate: {a.package!r} is not a lantern prepare package")
        repo = a.repo
        if not repo:
            with open(os.path.join(a.package, "MANIFEST.json"), encoding="utf-8") as f:
                rm = json.load(f).get("repo") or {}
                repo = rm.get("path") or rm.get("root") if isinstance(rm, dict) else str(rm)
        if not repo or not os.path.isdir(repo):
            sys.exit("lantern generate: could not determine repository root (pass --repo)")

        eff_backend = a.backend
        eff_mh = a.model_high
        eff_mf = a.model_fast
        eff_cmd = a.backend_cmd
        eff_url = a.base_url
        eff_key_env = a.api_key_env
        if a.llm:
            try:
                rl = parse_llm_spec(
                    a.llm, model_high=eff_mh, model_fast=eff_mf,
                    base_url=eff_url, api_key_env=eff_key_env, cmd=eff_cmd,
                )
            except ValueError as e:
                sys.exit(f"lantern generate: {e}")
            eff_backend = rl.backend_name
            eff_mh = rl.model_high
            eff_mf = rl.model_fast
            eff_cmd = rl.cmd
            eff_url = rl.base_url
            eff_key_env = rl.api_key_env
        elif eff_backend in PROVIDER_BY_KEY:
            eff_backend = PROVIDER_BY_KEY[eff_backend].backend_name
        if a.llm_fast and not a.model_fast:
            fs = a.llm_fast.strip()
            if ":" in fs:
                fh, ft = fs.split(":", 1)
                eff_mf = ft.strip() if PROVIDER_BY_KEY.get(fh.strip().lower()) else fs
            else:
                eff_mf = fs
        if a.plain and eff_backend == "none":
            sys.exit("lantern generate: --plain requires an LLM backend (pass --llm or --backend other than none)")

        ov = {k: v for k, v in (
            ("batch_tokens", a.batch_tokens),
            ("batch_files", a.batch_files),
            ("map_reduce_threshold", a.map_reduce_threshold),
            ("small_file_lines", a.small_file_lines),
            ("doc_symbol_ratio", a.doc_symbol_ratio),
            ("doc_comment_ratio", a.doc_comment_ratio),
            ("sample_base_lines", a.sample_base_lines),
            ("sample_sqrt_coeff", a.sample_sqrt_coeff),
            ("sample_max_lines", a.sample_max_lines),
            ("sample_strata", a.sample_strata),
            ("summarizer_backend", a.summarizer_backend),
            ("summarizer_model", a.summarizer_model),
            ("summarizer_base_url", a.summarizer_base_url),
            ("summarizer_api_key_env", a.summarizer_api_key_env or eff_key_env),
            ("summarizer_cmd", a.summarizer_cmd),
            ("doc_verify_lines", a.doc_verify_lines),
            ("reduce_max_cards", a.reduce_max_cards),
            ("reduce_batch_cards", a.reduce_batch_cards),
            ("reduce_batch_tokens", a.reduce_batch_tokens),
            ("skeleton_max_tokens", a.skeleton_max_tokens),
            ("llm_timeout", a.llm_timeout),
            ("llm_max_tokens", a.llm_max_tokens),
            ("llm_context_tokens", a.llm_context_tokens),
        ) if v is not None}
        if a.no_descriptors:
            ov["use_descriptors"] = False

        log = (lambda _: None) if (a.dry_run and a.json) else (lambda m: print(m, flush=True))
        try:
            res = run_generation(
                a.package, a.knowledge, repo, level=a.level, only=a.only,
                backend_name="none" if a.level == 0 else eff_backend,
                model_high=eff_mh, model_fast=eff_mf,
                cmd=eff_cmd, base_url=eff_url, api_key_env=eff_key_env, cache_dir=a.cache,
                skip_documented=a.skip_documented, audit_n=a.audit, workers=a.workers,
                settings_overrides=ov or None, dry_run=a.dry_run, config=a.config,
                update=a.update, log=log,
            )
            if a.plain:
                from lantern.generate.plain import run_plain

                plain_res = run_plain(
                    a.knowledge, backend_name=eff_backend, model=eff_mf,
                    cmd=eff_cmd, base_url=eff_url, api_key_env=eff_key_env,
                    cache_dir=a.cache, workers=max(1, a.workers), dry_run=a.dry_run,
                    timeout=a.llm_timeout or 240, config=a.config, log=log,
                )
                if a.dry_run and a.json:
                    res["plain"] = plain_res
        except (LLMError, ValueError) as e:
            sys.exit(f"lantern generate: {e}")
        if a.dry_run and a.json:
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0
        if a.dry_run:
            return 0
        return 1 if res.get("check_errors") else 0

    if a.cmd == "plain":
        from lantern.generate.llm import LLMError
        from lantern.generate.plain import run_plain
        from lantern.llm_config import parse_llm_spec

        if not os.path.isdir(a.knowledge):
            sys.exit(f"no such knowledge directory: {a.knowledge}")
        eff_backend = a.backend
        eff_model = a.model
        eff_cmd = a.backend_cmd
        eff_url = a.base_url
        eff_key_env = a.api_key_env
        if a.llm:
            try:
                rl = parse_llm_spec(a.llm, model_fast=eff_model, base_url=eff_url,
                                    api_key_env=eff_key_env, cmd=eff_cmd)
            except ValueError as e:
                sys.exit(f"lantern plain: {e}")
            eff_backend = rl.backend_name
            eff_model = rl.model_fast or rl.model_high
            eff_cmd = rl.cmd
            eff_url = rl.base_url
            eff_key_env = rl.api_key_env
        if not a.dry_run and eff_backend == "none":
            sys.exit("lantern plain: requires an LLM backend (pass --llm or --backend other than none)")
        try:
            res = run_plain(
                a.knowledge, backend_name=eff_backend, model=eff_model,
                cmd=eff_cmd, base_url=eff_url, api_key_env=eff_key_env, cache_dir=a.cache,
                workers=max(1, a.workers), only=a.only,
                batch_tokens=a.batch_tokens, timeout=a.llm_timeout,
                dry_run=a.dry_run, config=a.config,
                log=(lambda _m: None) if (a.dry_run and a.json) else (lambda m: print(m, flush=True)),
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
        from lantern.workspace import run_pipeline

        if bool(a.out) == bool(a.out_dir):
            sys.exit("lantern run: give exactly one of --out <page.html> or --dir <outdir>")
        work = os.path.abspath(
            a.work or os.path.join(os.path.dirname(os.path.abspath(a.out or a.out_dir)), ".lantern-work")
        )
        kdir = os.path.abspath(a.knowledge or os.path.join(work, "knowledge"))
        rc, _ = run_pipeline(
            a.repo,
            work=work,
            knowledge=kdir,
            out_file=a.out,
            out_dir=a.out_dir,
            single_file=bool(a.out),
            level=a.level,
            only=a.only,
            update=a.update,
            cli_llm=a.llm,
            cli_backend=a.backend,
            cli_llm_fast=a.llm_fast,
            model_high=a.model_high,
            model_fast=a.model_fast,
            backend_cmd=a.backend_cmd,
            base_url=a.base_url,
            api_key_env=a.api_key_env,
            workers=a.workers,
            skip_documented=a.skip_documented,
            plain=a.plain,
            no_fill=a.no_fill,
            embed_db=a.embed_db,
            snapshot=a.snapshot,
            snapshot_worktree=a.snapshot_worktree,
            no_exports=a.no_exports,
            snapshot_max_mb=a.snapshot_max_mb,
            math_dir=a.math,
            compdb=a.compdb,
            config_path=a.config,
            jobs=a.jobs,
            dot=a.dot,
        )
        return rc

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
