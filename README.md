# Lantern

Lantern explains a code base by levels in one HTML file that you open with a double click. It
indexes the code into one SQLite file, then `lantern build` writes a self-contained page (inline
CSS, JS and SVG, no network) that goes from the big picture down to every line:

    How it works:    overview  >  concepts (any depth)  >  group of files  >  file  >  code
    How it is built: layers   >  one layer                                >  file  >  code

Each level is one view; clicking a box (or zooming into it) goes into it and the view is replaced.
The two views are two ways into the same files: "How it works" follows the pipeline (what goes in,
the stages, what comes out), "How it is built" stacks the code in layers from the programs you run
down to the outside libraries, with the dependency arrows that go the wrong way drawn in red. The concepts, the
plain-language explanations and the flows between parts come from a content file
(`content.json`, below), which is Lantern's format for conceptual layers. The math comes from LaTeX
notes whose equation labels the code cites as `[IM label]`.

It is meant as an audit tool as much as a guide. The deepest level is always the actual file, every
line in order, as it was at the indexed commit (the hash is shown). Everything Lantern adds (notes,
links, equations) is a layer on top that one toggle hides, and every file has a "show the raw file"
view and a link to the working copy.

## Install

Requirements: Python 3.11 or newer (stdlib only), git, and:

* **libclang** for C and C++ indexing: the Homebrew LLVM (`brew install llvm`). Lantern looks
  under `/opt/homebrew/opt/llvm` (change with `index.llvm_prefix`). **scip-clang** is used instead
  when `indexer = "auto"` finds it on PATH.
* **Graphviz** for the diagrams: `brew install graphviz`. Without it the page shows lists instead.
* **A TeX installation** with `latex` and `dvisvgm` (MacTeX; `/Library/TeX/texbin` is searched
  first) for the equations. Without it the page shows each equation's LaTeX source.

No install step is needed: run `bin/lantern` from the checkout (or `python3 -m lantern` with the
checkout on PYTHONPATH). `pip install -e .` also works and gives a `lantern` command.

## Commands

    lantern index <repo> --compdb <compile_commands.json> --db <file.sqlite> [--config lantern.toml] [--jobs N]
    lantern build --db <file.sqlite> --content <content.json> --out <page.html> [--math <notes dir>] [--pdf <notes.pdf>]
                  [--commit <hash prefix>] [--cache <dir>] [--dot <path>] [--texbin <dir>]
    lantern info  --db <file.sqlite>
    lantern serve --db <file.sqlite> [--port 8765]      # the older live page, see below

For vesuvius (its config and content live in this repo so the vesuvius tree is not touched):

    bin/lantern index ~/Developer/vesuvius --config examples/vesuvius.toml \
        --compdb ~/Developer/vesuvius/build-check/compile_commands.json --db vesuvius.sqlite
    bin/lantern build --db vesuvius.sqlite --content examples/vesuvius/content.json \
        --math ~/Developer/vesuvius/docs/math --out vesuvius.html
    open vesuvius.html

`--math` is a directory with the `.tex` notes, `macros.tex`, `anchors.tsv` and, when the PDF has been
built there, its `.aux` (for equation numbers and PDF links) and `implemented_math.pdf`. Rendered
equations are cached by a hash of their source in `.lantern-cache/math` next to the output (or
`--cache`), so a rebuild only renders what changed. An equation that fails to render is shown as
LaTeX source; it never stops the build. Problems (files in no concept, unknown labels, symbols in
content.json that match nothing) are printed as warnings and listed in the page under
"How to read this page".

Indexing the same commit again replaces it; other commits stay in the database, and `build` and
`serve` use the latest unless `--commit` picks one.

Tests: `python3 -m unittest -v` from the repository root. They index the tiny C++ project in
`tests/sample` (copied to a temporary git repository), build its page from
`tests/sample/content.json` and `tests/sample_math`, check the database, the page data and, when
node is installed, run the page script against a minimal fake DOM over every route
(`tests/viewer_smoke.js`). The Graphviz and LaTeX test is skipped when those are missing.

## The page

* **Levels.** The overview shows the top concepts (for vesuvius: what you give it, the program,
  what you get back) and the flows between them. Each concept opens into its parts, as deep as the
  content file goes; a leaf concept opens into its files and the calls between them; a file opens
  into its functions and types with the calls between them; a symbol opens the code at its
  definition.
* **Diagrams.** Laid out by Graphviz at build time and embedded as SVG; every box is a link.
  Solid blue arrows are flows from content.json with their plain label (and the number of code
  links behind them). Dashed grey arrows are code links found by the indexer (calls and other
  references, summed per pair). Where a level has described flows, the code-only links between its
  parts are hidden until "Show code links" is pressed. Links that leave the current concept end at
  note-shaped stubs on the edge ("calls into Find the eigenvalues (12)", "called from Helper tools
  and tests (45)"), each a link to that place, so nothing floats unconnected. Every diagram also has
  its links as a list underneath.
* **Two views.** A toggle at the top switches between "How it works" (the concepts and flows) and
  "How it is built" (the layers, when content.json has them). On a file, code or symbol page the
  toggle keeps the page and switches the breadcrumb and outline to the other view; a file's panel
  always names both its stage (concept path) and its layer.
* **Layers.** The layers page draws each layer as a horizontal band, top to bottom, with the
  includes, calls and references between layers summed on the arrows (links that skip a layer,
  and those of the side layers such as tests, are behind "Show all links"). Opening a layer shows
  its files and the links between them, with the layers above and below as note-shaped boxes at
  the top and bottom. An arrow that goes upward (a file in a lower layer using one in a higher
  layer) is red; these layer breaks are listed in the side panel, in the build warnings and by the
  vesuvius validator. A layer with `external` is one box for the outside libraries, found from the
  `#include <...>` lines of every file.
* **Zoom.** The mouse wheel, a pinch or `+`/`-` zoom the current diagram (drag to move, `0` to
  reset). Zooming far into a box opens it: the box grows to fill the view and the next level fades
  in. Zooming far out goes up one level, where the box you came from is highlighted. The diagrams
  are static SVG laid out at build time; zooming only scales them.
* **Where you are.** The bar under the title is the navigation guide: the breadcrumb, the ladder of
  levels (Overview > Stage > Group > File > Function > Code, or Layers > Layer > File > Function >
  Code) with the current one marked, and a small map of the level above with your place
  highlighted (click it to go up). The outline on the left lists every level of the current view
  with the current place highlighted, the place in the URL hash (`#c/<concept>`, `#L`, `#l/<layer>`, `#f/<path>`,
  `#code/<path>:<line>`, `#s/<symbol id>`) so Back and Forward work, Escape for up one level, `/` for search.
* **Explanations.** The panel on the right shows the plain text, the analogy and the equations of
  whatever is open; diagram boxes and outline entries show a short version on hover. An
  explanation whose sha256 no longer matches the indexed text is tagged "may be out of date".
* **Math.** Equations attached to a concept (its `math`), a file (`anchors.tsv`) or a symbol
  (content.json `math` and `anchors.tsv`) are shown rendered, with their number and an
  "open in the PDF" link (`#nameddest=` from the hyperref destination in the `.aux`). In the code,
  `[IM label]` in a comment is a link that shows the equation.
* **Code.** The full file at the indexed commit with line numbers and light syntax colouring.
  With annotations on, each definition that has an explanation gets a note above it, and every
  indexed name links to its definition (hover for its plain text). "Show the raw file" shows the
  bare text; "open the working copy" opens the file on disk. Files that are concept members but are
  not indexed (README.md, Python tools) are shown as text from the working copy at build time.
* **Search.** Client side, over concept titles and texts, file paths and texts, and symbol names.

`lantern serve` still works and serves the older live page (a zoomable module map next to the
code). It loads Cytoscape.js, elkjs and CodeMirror from a CDN, so it needs network access; it does
not read content.json. `build` is the supported way to look at a project.

## content.json: conceptual layers

Lantern's format for the layers above the code. Every key except `concepts` is optional.

    {
      "project": {"title": "vesuvius", "plain": "3-6 plain sentences: what it computes, for whom, inputs, outputs"},
      "concepts": [
        {"id": "system", "title": "vesuvius, the eigenvalue solver", "parent": null, "order": 2,
         "plain": "2-5 plain sentences: what this part does and why",
         "analogy": "optional: a one-line comparison from everyday life",
         "members": [],                              // files, only on leaf concepts
         "math": ["solvers.slepc_eps:shift_invert"]  // optional [IM] labels central to this concept
        },
        {"id": "solve", "title": "Find the eigenvalues", "parent": "system", "order": 4, "plain": "...",
         "members": ["src/solvers/slepc_eps.cpp", "include/cs/solvers/slepc.hpp"]}
      ],
      "flows": [{"from": "solve", "to": "analyse", "label": "eigenvalues and eigenvectors"}],
      "layers": [
        {"id": "apps", "title": "Programs you run", "order": 0,
         "plain": "2-4 plain sentences: what this layer is responsible for and what it may rely on",
         "analogy": "optional",
         "members": ["apps/cs_eig.cpp", "apps/cs_sweep.cpp"]},
        {"id": "external", "title": "External libraries", "order": 8, "plain": "...", "members": [],
         "external": {"PETSc, SLEPc and MUMPS": ["petsc", "slepc", "mumps"], "MPI": ["mpi.h"]}},
        {"id": "tests", "title": "Tests", "order": 9, "side": true, "plain": "...", "members": ["tests/main.cpp"]}
      ],
      "files":   {"src/problem.cpp": {"plain": "3-6 plain sentences", "sha256": "<of the file text>"}},
      "symbols": {"cs::Problem::assemble": {"file": "src/problem.cpp", "plain": "1-3 plain sentences",
                                            "math": ["core.problem:assemble"], "sha256": "<of its source>"}}
    }

* **Concepts** (the pipeline, "How it works") form a tree of any depth. `parent: null` makes a top concept; the overview shows
  the top concepts (with a single top concept, the overview is that concept's view). `order` sorts
  siblings. Files belong to leaf concepts through `members`; every indexed file should belong to
  exactly one concept (the rest go to a "Not placed yet" concept, with a warning). Members that are
  not indexed (README.md, scripts) are shown as text.
* **Flows** may join any two concepts. In each view a flow is drawn between the visible parts that
  contain its ends, or as a stub when one end is outside.
* **Layers** describe the structure, separately from the concept tree: the same files arranged by
  what may use what. `order` 0 is the top layer (closest to the user); a layer may use the layers
  below it (larger `order`), and a use in the other direction is a layer break. Every indexed file
  belongs to exactly one layer (the rest go to a side layer "Not in a layer yet", with a warning).
  `side: true` puts a layer beside the stack (tests, tools): its links are never breaks. A layer
  with `external` holds no files; it maps each outside library to the starts of its include names,
  and the page shows which files and layers include it. Choose layers from the actual dependencies
  (the `relationships` table: includes, calls, uses), not from folder names. Without `layers`
  the page has only the "How it works" view.
* **Files** are keyed by path. `sha256` is of the file text; when it differs from the indexed text
  the explanation is tagged as possibly out of date.
* **Symbols** are keyed by qualified name, or by `name@path` when the same name is defined in
  several files (several programs' `main`). With a plain key, `file` says which definition is
  meant. `sha256` is of the symbol's source lines (start to end line, joined with newlines) or of
  its exact extent as indexed (`symbols.code_hash`).
* **Math labels** name equations or sections in the notes; a label with a suffix after a dot
  (`physics.viscoelastic:div_stress.x`) shows the whole equation.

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
  A free function defined in several files under one USR (each program's `main`) is keyed
  `<usr>@<path>`, one symbol per file.
* `lantern/backends/scip_backend.py`: runs scip-clang and reads `index.scip` with a small protobuf
  decoder (no dependency). It is tested on a hand-made index only; it has not been run against real
  scip-clang output yet. SCIP has no call graph, so calls and uses come from references inside a
  definition's enclosing range when the indexer emits one.

## Roadmap

1. Done: index, cross-references, config, plugin hook.
2. Done: the generated page with conceptual layers (content.json), Graphviz diagrams, plain
   explanations with stale flags, and the math from the notes. Then the structure view (layers,
   layer breaks), the navigation guide and semantic zoom.
3. Anchored flowcharts per function: nodes tied to line ranges, shown beside the code, marked stale
   when the symbol's code hash changes.
4. Sofia Flow (C++) as the second project, with its own content.json.
5. Later: more languages through indexer hooks (scip-python, scip-typescript, ...), diffs between
   two indexed commits.
