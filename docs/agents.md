# Using Lantern with AI Agents

Lantern is designed to serve both human readers and autonomous coding agents. This guide covers every integration path: the read-only MCP server, headless JSON CLI workflows, local assistant harnesses, and agent-authored curated knowledge.

---

## 1. Read-Only MCP Server (`lantern mcp`)

After running `lantern build .` (even at `--level 0` with zero LLM calls), any MCP-compatible client (Claude Code, Codex, Cursor, Windsurf, OpenCode, Antigravity, custom agent harnesses) can query the compiled `lantern.sqlite` database over stdio JSON-RPC 2.0.

### Print Ready-to-Paste Configuration

```bash
lantern mcp . --print-config
```

Example output:

```json
{
  "mcpServers": {
    "lantern": {
      "command": "lantern",
      "args": ["mcp", "/path/to/repo"]
    }
  }
}
```

`lantern mcp` supports both newline-delimited JSON and LSP `Content-Length` framing, opens `lantern.sqlite` read-only, and automatically reloads its connection whenever `lantern build` or `lantern update` replaces the database file.

### Available MCP Tools (9)

| Tool | Purpose |
| --- | --- |
| `get_architecture` | Project overview, concept tree, data flows, dependency layers, and layer breaks |
| `search_index` | Ranked search across concepts, layers, files, symbols, docs, and tours |
| `search_code` | Full-text FTS5 search across indexed source code |
| `get_symbol` | Symbol definition, signature, docstring, file/line span, note, and enclosing context |
| `read_lines` | Bounded line-range source read from the indexed repository snapshot |
| `get_graph_neighbors` | Direct callers, callees, imports, includes, inheritance, and uses for a file or symbol |
| `trace_impact` | Multi-hop upstream or downstream blast radius from a file or symbol |
| `trace_paths` | Shortest dependency or call paths between two files or symbols |
| `get_diff` | Structural commit diff summary, edge changes, and layer breaks (when built with `--diff`) |

### Available MCP Resources (3)

- `lantern://overview`: High-level project architecture and concept map
- `lantern://tours`: Curated or auto-generated guided tours
- `lantern://diff/latest`: Latest embedded structural diff (when present)

---

## 2. Headless CLI JSON Workflows

Agents running in a shell can query Lantern deterministically without scraping prose:

```bash
# Inspect environment, tools, detected languages, and available LLMs
lantern doctor . --offline --json

# Inspect resolved repo + global configuration
lantern config . --json

# Estimate pipeline cost and scope before generating
lantern build . --level 3 --estimate --json

# Multi-hop blast radius before editing a file or symbol
lantern trace lantern/kdb.py --direction callers --depth 3 --json

# Shortest call/dependency path between two modules
lantern trace lantern/cli.py lantern/build.py --json

# Structural diff + CI gate for architectural layer breaks (exits 2 on new breaks)
lantern diff main HEAD --json
lantern diff main HEAD --fail-on-layer-break --markdown
```

---

## 3. Live Assistant Bridge (`lantern assist`)

`lantern assist` exposes an authenticated loopback HTTP/SSE bridge (`127.0.0.1:8766`) so the browser viewer can drive a local coding agent directly against the active view.

### Supported Local Harnesses

| Harness | Command / Protocol |
| --- | --- |
| `claude` | `ClaudeStreamHarness`: `claude` stream-json subprocess in read-only mode |
| `acp` | `ACPHarness`: JSON-RPC 2.0 ACP over stdio (`codex --acp`, `gemini --experimental-acp`, `agy acp`, `opencode acp`, or custom `--agent <cmd>`) |
| `opencode` | `OpenCodeHarness`: connects to `opencode serve` on `127.0.0.1:4096` |
| `openai-compat` | `OpenAICompatStreamHarness`: SSE streaming for Ollama, LM Studio, OpenRouter, OpenAI, DeepSeek |

Start with auto-detection or an explicit harness:

```bash
lantern open . --assist
lantern assist . --harness acp --agent "codex --acp"
lantern assist . --llm opencode
```

### Spatial Viewer Actions (`lantern-actions`)

When replying inside `lantern assist` (or the in-browser AI assistant), an agent can emit a fenced `lantern-actions` JSON block to manipulate the viewer directly alongside its text answer:

````markdown
```lantern-actions
[
  {"type": "navigate", "route": "#f/lantern/workspace.py"},
  {"type": "annotate", "file": "lantern/workspace.py", "line": 42, "text": "Pipeline entry point"},
  {"type": "highlight", "targets": ["concept:pipeline", "file:lantern/workspace.py"], "caption": "Core orchestration path"},
  {"type": "tour", "title": "Build Pipeline", "steps": [
    {"route": "#f/lantern/cli.py", "line": 120, "note": "CLI dispatch"},
    {"route": "#f/lantern/workspace.py", "line": 42, "note": "6-stage runner"}
  ]},
  {"type": "replace_note", "target": "file:lantern/workspace.py", "text": "Plain-English summary"}
]
```
````

Supported action types (validated by `lantern/assist/harnesses.py:extract_actions()`):
1. `annotate`: attaches an inline explanation card beneath a code line (with a "Save as note" button when paired).
2. `highlight`: spotlights diagram nodes, layer bands, or file tiles with numbered badges and a caption bar.
3. `tour`: starts an interactive multi-step walkthrough bar across routes and lines.
4. `replace_note`: temporarily rewrites a lede/note in place with Undo and Save support.
5. `navigate`: navigates the viewer to a `#route`.

---

## 4. External Agent Knowledge-Authoring Workflow

Instead of relying solely on `lantern generate`, an autonomous coding agent can author and mechanically verify a repository's git-tracked `docs/lantern/` knowledge directory using Lantern's preparation and checking tools:

```bash
# 1. Index repository into SQLite
lantern index . --db .lantern/index.sqlite

# 2. Build deterministic structural evidence package (MANIFEST.json, skeleton/, evidence/, docs/, digest/)
lantern prepare . --index .lantern/index.sqlite --out .lantern/pkg

# 3. Generate token-budgeted Phase-2 context packs for subagents
lantern packs .lantern/pkg --pack-tokens 24000 --pilot

# 4. Author or edit JSON files under docs/lantern/
#    (project.json, concepts.json, layers.json, glossary.json, folders.json, tours.json, files/*.json)

# 5. Stamp SHA-256 hashes and citation snapshots, fill standard statement regions, and verify
lantern stamp --knowledge docs/lantern --repo . --index .lantern/index.sqlite
lantern fill-regions --knowledge docs/lantern --index .lantern/index.sqlite --repo .
lantern check --knowledge docs/lantern --index .lantern/index.sqlite --repo .

# 6. Run deterministic quality gates (concept clustering, coverage, cross-checks, audit sampling)
lantern checks .lantern/pkg concepts --knowledge docs/lantern
lantern checks .lantern/pkg coverage --knowledge docs/lantern
lantern checks .lantern/pkg crosscheck --knowledge docs/lantern

# 7. Compile merged DB and offline viewer
lantern build-db --index .lantern/index.sqlite --knowledge docs/lantern --out .lantern/lantern.sqlite
lantern build --db .lantern/lantern.sqlite --dir .lantern/site
```

See [docs/knowledge-agent-instructions.md](knowledge-agent-instructions.md) for the full step-by-step autonomous agent specification.

---

## 5. Publishing Static Showcases

Every chunked build works on static web hosting with zero backend:

```bash
lantern build /path/to/repo --level 3 --dir /path/to/out --no-exports
```

Visitors browsing the published HTTPS site can explore every diagram, CFG, trace, diff, doc, and tour, and can optionally connect their own OpenRouter account (OAuth PKCE) or API key in the browser to use the built-in AI assistant with in-browser tools and spatial actions.
