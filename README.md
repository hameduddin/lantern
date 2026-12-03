# Lantern

Lantern indexes a code base into one SQLite file and serves one web page for exploring and
auditing it. The page is a zoomable map (system, modules, files, symbols, code) next to the real
code, with cross-references, callers and callees, and a search box.

It is meant as an audit tool as much as a browser. The deepest level is always the actual file,
every line in order, as it was at the indexed commit (the hash is shown). Everything Lantern adds
(cross-reference markers now; notes, plain names, flowcharts and explainers later) is a layer on top
that one toggle hides, and every file has an "open raw file" link that serves the stored text
byte for byte.

Status: step 1 (indexer, server, page) for C and C++.

## Install

Requirements: Python 3.11 or newer (stdlib only), git, and one C++ indexer:

* **libclang** (used today): the Homebrew LLVM, which ships libclang and its Python bindings:
  `brew install llvm`. Lantern looks under `/opt/homebrew/opt/llvm` (change with `index.llvm_prefix`).
* **scip-clang** (preferred when present): put the `scip-clang` binary from
  github.com/sourcegraph/scip-clang/releases on PATH. With `indexer = "auto"` Lantern uses it
  when it is found and falls back to libclang otherwise.

No install step is needed: run `bin/lantern` from the checkout (or `python3 -m lantern` with the
checkout on PYTHONPATH). `pip install -e .` also works and gives a `lantern` command.

The page loads Cytoscape.js, elkjs, cytoscape-elk and CodeMirror 5 from cdn.jsdelivr.net, so the
browser needs network access. There is no npm build step.

## Commands

    lantern index <repo> --compdb <compile_commands.json> --db <file.sqlite> [--config lantern.toml] [--jobs N]
    lantern serve --db <file.sqlite> [--port 8765] [--host 127.0.0.1] [--commit <hash prefix>]
    lantern info  --db <file.sqlite>

Example for vesuvius (its config lives in this repo so the vesuvius tree is not touched):

    bin/lantern index ~/Developer/vesuvius --config examples/vesuvius.toml         --compdb ~/Developer/vesuvius/build-check/compile_commands.json --db vesuvius.sqlite
    bin/lantern serve --db vesuvius.sqlite      # then open http://127.0.0.1:8765/

Indexing the same commit again replaces it; other commits stay in the database, and `serve`
shows the latest unless `--commit` picks one.

Tests: `python3 -m unittest -v` from the repository root. They index the tiny C++ project in
`tests/sample` (copied to a temporary git repository) and check the database and the endpoints.

## The page

* **Map (left).** Modules start closed. Click a module to open it into its files, click a file to
  open it into its top-level symbols (plus out-of-line member definitions, so `src/problem.cpp`
  shows `cs::Problem::assemble`). Edges are references and calls, summed at whatever level is
  visible (one edge per pair, width shows the count) and laid out top to bottom, callers above callees. Edges take the colour of their source module; hover or select a node to highlight its links and dim the rest. "Min links" drops weak edges; include edges are a separate toggle. Files that differ from the commit have a red border.
  A bar above the map holds a breadcrumb (Project > module > file > symbol, each part clickable), Up (or Escape), Reset and Fit. Clicking an open module or file closes it. The open set is in the hash (`#open=m1,f3`), so browser Back works.
* **Code (right).** The whole file, read only, with the selected symbol's lines highlighted.
  References are underlined: click one to go to its definition; click a definition or declaration
  to list its references. The gutter dot marks where each outline symbol starts.
* **Details (below the code).** Definition, declarations, callers, callees, references (with the
  line text and the enclosing symbol), members, bases and overrides, plugin facts.
* **Header.** Commit hash and branch (full hash and indexer on hover), search, the annotations
  toggle (off shows the bare file), edge toggles.
* **Raw file.** `/raw/<path>` returns the stored text. The file bar also says when the working copy
  has changed since indexing.
* URLs carry the state: `#sym=<id>`, `#file=<path>&line=<n>`.

## Configuration: lantern.toml

Read from `--config`, else `<repo>/lantern.toml`, else defaults. Every key is optional.

    [project]
    name = "vesuvius"                       # default: the directory name

    [index]
    languages = ["cpp"]                     # which file extensions to store and index
    indexer = "auto"                        # auto | scip-clang | libclang
    compdb = "build/compile_commands.json"  # relative to the repo; --compdb overrides
    extra_args = []                         # appended to every compile command (libclang)
    llvm_prefix = "/opt/homebrew/opt/llvm"
    scip_clang = "scip-clang"
    jobs = 0                                # 0 = number of CPUs

    [paths]
    exclude = ["third_party/**", "refs/**"] # added to the defaults (third_party, build*, ...)
    keep_default_exclude = true
    include = ["tools/*.py"]                # extra files to store as text (no symbols yet)

    [[modules]]                             # first match wins; unmatched files group by directory
    name = "solvers"
    paths = ["include/cs/solvers/**", "src/solvers/**"]

    [plugin]
    module = "tools/lantern_plugin.py"      # file relative to the repo, or a dotted module name
    any_key = "value"                       # handed to the plugin as ctx.options

Globs: `*` stays inside one directory, `**` crosses directories, a pattern without `/` matches
the file name anywhere. Files come from `git ls-files` (tracked plus untracked, not ignored).

## Plugin hook

A plugin adds project-specific facts without changing Lantern. It is a Python module with any of:

    NAME = "vesuvius"

    def module_of(path):          # relative path -> module name, or None for the lantern.toml rule
        ...

    def facts(ctx):               # called after loading; yields dicts
        yield {"kind": "run_key", "value": "Wi.value", "symbol": "cs::Args::parse",
               "file": "src/args.cpp", "line": 120}

`ctx` has `repo`, `config`, `options`, `db` (sqlite3 connection), `commit_id`, and helpers
`files()`, `symbols(kind=None)`, `symbol(qualified_name_or_key)`. Facts go to the `facts` table
and show on the symbol's detail panel. `tests/sample/lantern_plugin.py` is a minimal example.
No vesuvius plugin exists yet.

## Schema

`lantern/schema.sql` is the reference. Lines and columns are 1-based, end column exclusive, columns
in characters.

| Table | What it holds |
|---|---|
| projects | name, root, resolved config |
| commits | one row per indexing run: git hash, branch, dirty flag, time, indexer and version |
| modules | module names per commit |
| files | path, language, module, sha256, git blob id, modified-vs-commit flag, line count, full text |
| symbols | stable key (clang USR or SCIP symbol), name, qualified name, display name, kind, parent, file, full extent, name position, defined flag, signature, doc comment, code hash |
| occurrences | every place a symbol's name appears: file, range, role (definition, declaration, reference), enclosing symbol |
| relationships | one row per site: calls, uses (non-call references from inside a symbol), inherits, overrides (symbol to symbol), includes (file to file) |
| facts | plugin output |
| plain_names, explainers, annotations, flowcharts | empty for now; keyed by symbol key plus code hash (or anchor hash) so they survive re-indexing and can be flagged stale |

Only symbols declared in the stored files are kept; references to the standard library or to
excluded directories are dropped. Function parameters and local variables are not symbols.

## Indexer backends

Both produce the same records (`lantern/model.py`) and share the loader (`lantern/index.py`).

* `lantern/backends/libclang_backend.py`: one libclang parse per translation unit, run as parallel
  worker processes. MPI compiler wrappers (`mpicxx`) are asked for their include flags, and the
  Homebrew clang resource directory is added. Calls come from call expressions, so the call graph
  is exact for direct and member calls; virtual dispatch shows the call to the base method.
  Overrides come from `clang_getOverriddenCursors`. References to template instances map to the template.
* `lantern/backends/scip_backend.py`: runs scip-clang and reads `index.scip` with a small protobuf
  decoder (no dependency). It is tested on a hand-made index only; it has not been run against real
  scip-clang output yet. SCIP has no call graph, so calls and uses come from references inside a
  definition's enclosing range when the indexer emits one.

## Roadmap

1. **Done: index, serve, map, code, cross-references, search, config, plugin hook.**
2. Anchored Mermaid flowcharts per function: nodes tied to line ranges, shown beside the code,
   marked stale when the symbol's code hash changes.
3. Plain names and pre-generated explainers per symbol and module, keyed by code hash; annotation
   layer (margin and collapsible notes) with stale flags.
4. Sofia Flow (C++) as the second project.
5. Later: live probing (run a function or test from the page), more languages through indexer hooks
   (scip-python, scip-typescript, ...), diffs between two indexed commits.
