# Lantern

Lantern explains a code base by levels in one HTML file that you open with a double click. It
indexes the code into SQLite, joins the index with the project's knowledge files into a knowledge
database, then `lantern build` writes from that database alone a self-contained page (inline
CSS, JS and SVG, no network) that goes from the big picture down to every line:

    Concepts:    overview  >  concepts (any depth)  >  group of files  >  file  >  code
    Architecture: layers   >  one layer                                >  file  >  code

Each level is one view; clicking a box (or zooming into it) goes into it and the view is replaced.
The two views are two ways into the same files: "Concepts" follows the pipeline (what goes in,
the stages, what comes out), "Architecture" stacks the code in layers from the programs you run
down to the outside libraries, with the dependency arrows that go the wrong way drawn in red. The concepts, the
plain-language explanations and the flows between parts come from the knowledge files, kept in the
project's own repository (`docs/lantern`, below), which are Lantern's format for conceptual layers. The math comes from LaTeX
notes whose equation labels the code cites in a comment tag, `[IM label]` by default (`[math] code_tag`).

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

    lantern run      <repo> (--out <page.html> | --dir <outdir>) [--level 0..4] [--only <scope>] [--update] [--plain]
                     [--backend <claude-cli|agy-cli|anthropic-api|openai|deepseek|gemini|openai-compat|cmd|none>]
                     [--workers N] [--skip-documented] [--embed-db] [--math <dir>] [--compdb <file>] [--config lantern.toml]
    lantern index    <repo> --db <name.index.sqlite> [--compdb <compile_commands.json>] [--config lantern.toml] [--jobs N]
    lantern prepare  <repo> --out <package> [--config lantern.toml] [--since <package>] [--index <name.index.sqlite>]
    lantern packs    <package> (--knowledge <dir> | --pilot --files <a,b,...|@list>) --pack-tokens N [--style <card.md>]
    lantern checks   <package> <check> [options] [--out <result.json>]      # exit 0 pass, 1 fail
    lantern generate <package> --knowledge <repo>/docs/lantern [--repo <repo>] --level <0..4>
                     [--only <scope>] [--update] [--plain] [--backend <claude-cli|agy-cli|anthropic-api|openai|deepseek|gemini|openai-compat|cmd|none>]
                     [--model-high <m>] [--model-fast <m>] [--skip-documented] [--audit N] [--workers N] [--dry-run]
    lantern plain    <knowledge> [--backend <name>] [--model <m>] [--only <filter>] [--workers N] [--dry-run] [--json]
    lantern build-db --index <name.index.sqlite> --knowledge <repo>/docs/lantern --math <repo>/docs/math
                     --out <name.lantern.sqlite> [--pdf <notes.pdf>] [--commit <hash prefix>]
    lantern build    --db <name.lantern.sqlite> (--out <page.html> | --dir <outdir>) [--cache <dir>] [--dot <path>] [--texbin <dir>]
                     [--snapshot | --snapshot-worktree] [--snapshot-git] [--embed-db] [--snapshot-max-mb N] [--repo <repo>]
                     [--keep-root]
    lantern extract  <page.html> <outdir> [--force]             # writes out what the page embeds
    lantern check    --knowledge <repo>/docs/lantern --index <name.index.sqlite> --repo <repo> [--math <repo>/docs/math]
    lantern stamp    --knowledge <repo>/docs/lantern --index <name.index.sqlite> --repo <repo> [--dry-run]
    lantern reanchor --knowledge <repo>/docs/lantern --repo <repo> [--index <name.index.sqlite>] [--rev <git rev>] [--dry-run]
    lantern fill-regions --knowledge <repo>/docs/lantern --index <name.index.sqlite> --repo <repo> [--dry-run]
    lantern info     --db <file.sqlite>
    lantern assist   --db <name.lantern.sqlite> [--serve <page.html|outdir>] [--knowledge <dir>] [--repo <repo>]
                     [--harness auto|acp|claude|opencode] [--agent "<cmd>"] [--model <m>] [--port 8766] [--open]
    lantern serve    --db <name.index.sqlite> [--port 8765]      # the older live page, see below

The pipeline: `index` reads the code (the index database, rebuildable); `build-db` adds the
knowledge files and the math notes (the knowledge database); `build` renders the page from the
knowledge database only, without an LLM, in seconds. `lantern run <repo> --dir out --level 1`
runs the full six-step pipeline (`index` -> `prepare` -> `generate` -> `fill-regions` -> `build-db`
-> `build`) in one command, and `--update` incrementally re-anchors shifted regions, prunes deleted
files, places newly added files, and regenerates only stale items. Both databases are generated and
stay out of git; the knowledge files are versioned with the code they describe.

### Viewer highlights

* **Canvas default layout (`V` toggles Panes):** diagrams fill the window with vector zoom and pan,
  a right-side `Details` explanation sheet (`i`), collapsible level headers (`Hide info`), and
  capped expandable folder lists.
* **Decluttered diagrams:** tiered architectural block rows, polyline arrows snapped cleanly to
  rounded rectangle borders, merged mutual edges, backbone pruning on dense code-only views,
  clickable `+N more` overflow menus, and hover focus dimming.
* **Architecture deepening layers:** color-coded `L1..LN` bands with a `Top -> Base` depth rail,
  downward link counts and upward break badges between layers, individual and global collapse
  toggles, and live trace badges on collapsed layers.
* **Compact file overviews:** `Compact | List | Cards` toggle bar, live filter box, and collapsible
  folder groups wherever files are listed.
* **Clickable level ladder & Export menu:** every populated level in the breadcrumb ladder jumps up
  or opens a scoped filterable picker; the top-bar Export menu always offers SVG diagram and JSON
  overview downloads alongside any embedded database or source zip exports.
* **In-viewer AI assistant:** an optional `AI` button in the top bar connects to browser-direct
  transports (local Ollama or LM Studio on `127.0.0.1`, OpenRouter OAuth PKCE, or direct API keys)
  or a local `lantern assist` bridge backed by CLI or ACP coding agents (such as Claude Code,
  OpenCode, or `--agent "gemini --acp"` / `"codex --acp"`). Right-clicking code lines, diagram
  nodes, layers, symbols, regions, or selecting code opens spatial actions (`Explain here`,
  `Trace connections`, `Rewrite in plain English`, `Ask assistant...`) that render inline
  annotations, diagram spotlights, guided tours, or in-place plain-English note updates, with
  optional write-back to `knowledge/` when `--knowledge` is passed and the user explicitly saves.

For vesuvius (config and knowledge in `docs/lantern` of the vesuvius repo):

    V=~/Developer/vesuvius
    bin/lantern index $V --db vesuvius.index.sqlite          # finds $V/docs/lantern/lantern.toml
    bin/lantern build-db --index vesuvius.index.sqlite --knowledge $V/docs/lantern --math $V/docs/math \
        --out vesuvius.lantern.sqlite
    bin/lantern build --db vesuvius.lantern.sqlite --out vesuvius.html
    bin/lantern check --knowledge $V/docs/lantern --index vesuvius.index.sqlite --repo $V --math $V/docs/math
    open vesuvius.html

`--math` is a directory with the `.tex` notes, `macros.tex`, `anchors.tsv` and, when the PDF has been
built there, its `.aux` (for equation numbers and PDF links) and `implemented_math.pdf`. Rendered
equations are cached by a hash of their source in `.lantern-cache/math` next to the output (or
`--cache`), so a rebuild only renders what changed. An equation that fails to render is shown as
LaTeX source; it never stops the build. Problems (files in no concept, unknown labels, symbol
notes that match nothing) are printed as warnings and listed in the page under
"How to read this page".

Indexing the same commit again replaces it; other commits stay in the index database, and
`build-db` and `serve` use the latest unless `--commit` picks one. The knowledge database holds
one commit.

`check` validates the knowledge files (the concept tree, flows, layers, regions and their
partitions, math labels, `[[references]]`, provenance, and that every sha256 still matches its
text) and lists gaps (indexed files without a note, concept or layer) and warnings (a non-empty
`analogy` field) without failing on them.
`reanchor` re-attaches knowledge after lines moved (next section but one).

**Exports.** `build` can embed downloads in the page, each a zip with a manifest (kind, project,
commit, date, and per file its path, size and sha256), offered in the page's Export menu:

* `--snapshot`: the source files at the indexed commit ("Export files"). The repository (`--repo`,
  default the root recorded in the database) must hold that commit; a missing commit is an error,
  never a silent fall back to the working tree. Submodules are left out.
* `--snapshot-worktree`: the working tree instead, explicitly: the files git does not ignore
  (`git ls-files -co --exclude-standard`), or every file when the folder is not a git repository.
  The untracked files it takes are listed as a warning. The output page, the equation cache,
  Lantern's own databases and any page that carries Lantern exports are always left out.
* When the project is a folder inside a larger git repository, both take only that folder, with
  paths relative to it.
* `--snapshot-git`: a git bundle of the indexed commit and its history ("Export with history"),
  fetched into a scratch repository without reading every blob. It holds the whole repository,
  also when the project is only a folder of it (the build warns then). A shallow clone has no
  history to bundle: the build stops and says to run `git fetch --unshallow` first.
* `--embed-db`: a copy of the knowledge database ("Export knowledge database") with the build
  machine's folders taken out: the root of the indexed checkout leaves every text where a path
  starts (`<root>/` goes, the bare root becomes `.`; the rule the page uses too, so URLs and
  neighbouring paths stay), `projects.root` is emptied, and the paths in `knowledge_meta` and the
  stored config (index, knowledge folder, config file, compile database, any absolute path or
  `file://` URL, spaces included) become file names. The
  statistics tables are computed again and the copy is vacuumed, so no old row or page still holds
  the root. File texts stay as indexed. Any text that still holds the root, and any absolute path
  left outside the file texts (with an example), is named in the build log.
* `--snapshot-max-mb N` (default 50): the most the exports may take together. The size is
  estimated first and the build stops before writing anything bigger.

`lantern extract <page.html> <outdir> [--force]` writes what a page embeds back to files. It checks
every entry of every export first: listed in the zip's manifest, with the hash the manifest gives,
at a name that stays in the folder and passes through no symbolic link. Only then does it write
anything. A symbolic link among the source files that ends outside `files/` (the extracted tree),
followed through the other links as the filesystem would, or that has an absolute target, is left
out and the log lists it; the rest is written. On a disk that ignores case (tested in the output
folder), names that differ only in case would be one file, so they are left out and listed; on
other disks they are all written. A folder that is not empty is refused unless `--force`, which
replaces files of the same name. File modes come from the manifest.

`fill-regions` makes the coverage of every indexed C++ file complete and deterministic: each line that
no region covers (blank lines, and a closing brace right after a covered line, count as covered) is
grouped into units taken from the index (includes, namespaces, using-declarations, classes and
structs, functions, Catch2 test cases, comment blocks, declaration groups) and written as a top-level
region of kind `auto` with provenance `generated_by "lantern fill-regions"`. A function or class
takes its symbol note; without one the note says in words what the signature gives (parameter
count, whether it returns a value) and that no note is written yet. A note never repeats the code or
its title. Comment blocks are not regions: a comment extends the region it describes (the next one,
or the previous one when it trails it and a blank line follows). The leading includes, defines,
using-declarations and forward declarations form one region titled "Preamble". Namespace openers
join the next region, namespace closers and lone closing braces the previous one; written regions
are extended the same way, with their first and last partition children. Written regions keep their
text; earlier auto regions are replaced, so it can be run again after notes were added. `--dry-run` only reports the uncovered lines before and after. The knowledge database and the
page read the auto regions like any other region (kind `auto`, role in the region JSON).

Tests: `python3 -m unittest -v` from the repository root. They index the tiny C++ project in
`tests/sample` (copied to a temporary git repository), build its knowledge database from
`tests/sample/docs/lantern` and `tests/sample_math` and its page from that, re-anchor its regions
after inserting comment lines, index a small Python package, check the database, the page data and, when
node is installed, run the page script against a minimal fake DOM over every route
(`tests/viewer_smoke.js`). The Graphviz and LaTeX test is skipped when those are missing.

## The page

One self-contained HTML file (no network, no CDN). The diagrams are laid out by Graphviz at build
time; the script draws text, cards and the code on top. Views the page never draws get no layout
(a leaf concept that is the only top concept is shown as a grid of its files), and a view with more
than 600 boxes is shown as a list instead of a drawing, since Graphviz would take minutes on it.
The build log counts the equations that should render and how many did; section labels and labels
missing from the notes are counted apart.

* **Two layouts of the same page.** "Panes | Canvas" in the top bar (key `V`) switches between
  them; the choice is kept in the browser and the hash routes are the same in both.
  * **Panes:** the outline on the left (`O`), the view in the middle, the explanation on the
    right (`]` folds it).
  * **Canvas:** the diagram fills the window and zooms by changing the SVG viewBox, so lines stay
    sharp and the names stay at one size from the type scale. A box shows its title, then the first
    sentence of its explanation (or its counts) only when that fits with 10 px to spare. When a box
    fills about 40 percent of the stage the view moves into it with an animation; zooming out past
    the whole level goes up one, with the box you came from marked. Clicking a box also opens it.
    Groups show their file cards and files the code with margin notes. "Details" (`i`) slides in
    the right-pane content as a sheet; Esc, `i` or its close button closes it, and the view pans so
    the sheet never covers the selected box. When a name would not fit at the whole-level zoom the
    canvas starts zoomed in from the top instead, so no name is dropped.
* **Diagrams (both layouts).** Names are laid out from the SVG geometry once per view and again,
  debounced, when the window size changes. Arrows are separate hover targets with a wide hit area;
  the card says in words how the two ends are related (calls, includes, references, mainly which
  names), the data that flows and the top five calls with file:line. Box cards never carry arrow
  details.
* **Linked highlighting.** Hovering a part, file, definition, caller, math card or link in the
  explanation lights the matching box, arrow, file card or code region, and the code scrolls to it;
  hovering a box, arrow, card or region lights the matching explanation items.
* **Code.** The source exactly as indexed. Every region is tinted at rest with a gutter bar offset
  by its nesting, stronger on hover; regions of kind `auto` have a teal bar. The margin holds the
  notes at the height of their first line; `A` shows or hides them.
* **Data.** The page's content comes only from the knowledge database given with `--db` (a unit
  test builds the page with the knowledge directory and the index database moved away). Besides
  it, `build` reads and writes the equation cache, and reads the repository only for the
  exports above (`--snapshot`, `--snapshot-worktree`, `--snapshot-git`). The absolute path of the
  indexed checkout is left out of the page, since it names the builder's folders; `--keep-root`
  keeps it for local use, and only then does a file offer "Open the working copy". Without it the
  notes PDF is linked by its file name, so it must sit next to the page (the build log says so);
  with it the PDF is linked where it is.
* **Settings** (the gear in the top bar, kept in the browser). Colours: light, dark or follow the
  system; dark mode has its own value for every colour token, the diagrams included, and printing
  is always light. Text size: smaller, default, larger or largest, a share of the browser's own
  text size, so the browser setting still counts. Code: "Fold boilerplate" (on by default) folds
  the spans the index marks as boilerplate (error checks, logging, includes) into one row each;
  clicking the row opens it, and a line a link jumps to is never folded.
* **Focus mode** (`F`, or the Focus button above the code): the outline and the right pane go, so
  only the middle view shows; Esc or `F` again leaves.
* **Extension points.** `window.Lantern` has `registerTab` (sheet tabs; the three built-in tabs
  register through it), `registerAction` ("Try it", "Check this" and "Test this" are registered
  and shown disabled: they need the local helper, planned) and `registerBadge` (badges on blocks
  and equations computed from the facts of a target id).

### Interaction log

On by default (a red dot in the strip while recording; switch off in settings). Events go to
IndexedDB in this browser, in a database of the page's own project and commit
(`lantern-log:<project>:<commit>`, at most 50,000 events, oldest dropped), so pages opened in the
same browser never mix their logs. "Export log" saves this page's events as JSON lines; nothing
leaves the page unless `window.LANTERN_LOG_ENDPOINT` is set, in which case batches are POSTed there
as JSON arrays. Every event names its `project` and `commit` (the first 12 characters). One event:

    {"time": "2026-12-03T10:15:02.120Z", "session": "<session id>", "project": "vesuvius",
     "commit": "0df91208df5a", "type": "viewport",
     "target": "concept:solve", "view": "flow", "route": "concept:solve",
     "visible": ["file:src/solvers/slepc_eps.cpp", "..."], "centered": "file:src/solvers/slepc_eps.cpp", "lod": 3}

Targets are stable knowledge ids, never DOM ids: `concept:<id>`, `layer:<id>`, `layers`,
`folder:<path>`, `file:<path>` (`file:<path>:<line>` for a line), `symbol:<qualified name>@<path>`,
`region:<path>:<a>-<b>`, `eq:<label>`, `edge:<from>><to>`, `top`. Types:

* `session` (project, `commit`), `view` (a route change, with `level`), `dive` and `leave`
  (zooming into or out of a box), `search` (the query, `to` the chosen result), `equation`,
  `copy-path`, `help`, `escape`;
* `toggle` with `on` (or `layout`): target `panel`, `outline`, `focus`, `notes`, `layout`,
  `details`, `code-links` or `raw-colours`;
* `fold` (a fold opened, `<path>:<line>`), `option` (a setting, with `value`; `reset` and
  `reset-undo`), `export` (the kind downloaded);
* the lookup sheet: `lookup` (with `from`), `lookup-go`, `lookup-resize` (`h`), `pin` (`on`),
  `preview`.


`lantern serve` still works and serves the older live page (a zoomable module map next to the
code). It loads Cytoscape.js, elkjs and CodeMirror from a CDN, so it needs network access; it does
not read the knowledge. `build` is the supported way to look at a project.

## Knowledge files (docs/lantern): conceptual layers

Lantern's format for the layers above the code, kept in the project's repository next to the code
it describes (vesuvius: `docs/lantern/`). One directory:

    project.json               {"format": 1, "project": {...}, "settings": {...}}
    concepts.json              {"concepts": [...], "flows": [...]}
    layers.json                {"layers": [...]}
    files/<source path>.json   one per source file: {"path": "src/problem.cpp", "note": {...},
                               "symbols": {"<key>": {...}}, "regions": [...], "facts": [...]}
    lantern.toml               the index configuration (found by lantern index when not at the repo root)

Split per source file so that a change to one file touches one knowledge file. In memory (and
below) the directory reads as one content object; `lantern/knowledge.py` has `load`, `split`
and `join`, and `tools/split_content.py` turns an old single `content.json` into a directory and
checks that it reads back unchanged. A symbol note in `files/<path>.json` belongs to that file
(its `file` is implied).

**Provenance.** Every item (the project, each concept, flow, layer, file note, symbol note and
region) carries

    "provenance": {"generated_by": {"model": "claude-sonnet-5-5", "prompt": "content", "version": "draft-1", "date": "2026-12-03"},
                   "inputs": {"file:src/problem.cpp": "<sha256 of that input>"},
                   "reviewed": null,                       // or {"by": "<name>", "date": "<date>"}
                   "reanchored": {"date": ..., "commit": ..., "from": [a, b] or "<old sha256>", "method": "exact|comments|window|absorbed"}}

`reanchored` is added by `lantern reanchor`. The knowledge database lists the items nobody has
reviewed (view `unreviewed_items`).

The content object (each item may also hold its provenance; every key except `concepts` is optional):

    {
      "project": {"title": "vesuvius", "plain": "3-6 plain sentences: what it computes, for whom, inputs, outputs"},
      "concepts": [
        {"id": "system", "title": "vesuvius, the eigenvalue solver", "parent": null, "order": 2,
         "kind": "program",                          // optional: this concept is a program
         "plain": "2-5 plain sentences: what this part does and why",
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
         "members": ["apps/cs_eig.cpp", "apps/cs_sweep.cpp"]},
        {"id": "external", "title": "External libraries", "order": 8, "plain": "...", "members": [],
         "external": {"PETSc, SLEPc and MUMPS": ["petsc", "slepc", "mumps"], "MPI": ["mpi.h"]}},
        {"id": "tests", "title": "Tests", "order": 9, "side": true, "plain": "...", "members": ["tests/main.cpp"]}
      ],
      "files":   {"src/problem.cpp": {"plain": "3-6 plain sentences", "sha256": "<of the file text>"}},
      "symbols": {"cs::Problem::assemble": {"file": "src/problem.cpp", "plain": "1-3 plain sentences",
                                            "math": ["core.problem:assemble"], "sha256": "<of its source>"}}
    }

* **analogy** (concepts and layers, any item in older files): kept so that older knowledge files still
  load and stays in the knowledge database, but the page never shows it and `lantern check` warns
  for any non-empty one. The project's rule is plain technical text without analogies: write the
  point into `plain` instead.
* **Concepts** (the pipeline, the "Concepts" tab) form a tree of any depth. `parent: null` makes a top concept; the overview shows
  the top concepts (with a single top concept, the overview is that concept's view). `order` sorts
  siblings. Files belong to leaf concepts through `members`; every indexed file should belong to
  exactly one concept (the rest go to a "Not placed yet" concept, with a warning). Members that are
  not indexed (README.md, scripts) are shown as text. `"kind": "program"` marks a concept that holds
  a program: the page calls its level Program and its children stages. It is the only value `kind`
  takes (`lantern check` refuses others); without it the page shows no Program level.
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
  the page has only the "Concepts" view.
* **Files** are keyed by path. `sha256` is of the file text; when it differs from the indexed text
  the explanation is tagged as possibly out of date.
* **Symbols** are keyed by qualified name, or by `name@path` when the same name is defined in
  several files (several programs' `main`). With a plain key, `file` says which definition is
  meant. `sha256` is of the symbol's source lines (start to end line, joined with newlines) or of
  its exact extent as indexed (`symbols.code_hash`).
* **Math labels** name equations or sections in the notes; a label with a suffix after a dot
  (`physics.viscoelastic:div_stress.x`) shows the whole equation.
* **Regions** (`"regions": {"<path>": [{"lines": [a, b], "kind": "function|section|math|check|loop|group|line",
  "title": "...", "plain": "...", "parent": <index or null>, "math": ["label"], "sha256": "<of lines a..b joined with newlines>"}]}`)
  are written commentary on line ranges, shown as the code's abstraction cards and margin notes.
  A range whose sha256 no longer matches is marked stale. Without regions the page builds the
  sections from the syntax tree.
* **References.** In any `plain`, `[[name]]` (or `[[name|shown text]]`) links to a concept,
  layer, folder, file, symbol (`name` or `name@path`) or equation label; a backticked name links
  when it resolves to exactly one place.
* **Facts** (`"facts": [{"target": "<stable id>", "kind": "...", "payload": {...}}]`) are shown as
  badges on the target. In the directory they sit in the file their target belongs to.

## Knowledge database (lantern build-db)

One SQLite file: the index tables copied from the index database (one commit; the plugin's facts
renamed `plugin_facts`) plus the tables of `lantern/knowledge_schema.sql`. Every row names its
target by a stable id: `top`, `concept:<id>`, `flow:<from>><to>`, `layer:<id>`, `folder:<path>`,
`file:<path>`, `symbol:<qualified name>@<path>`, `region:<path>:<a>-<b>`, `eq:<label>`.

| Table or view | What it holds |
|---|---|
| knowledge_meta | where it came from, when, the math macros, the PDF link |
| project_note, concepts, concept_members, flows, layers, layer_members | the conceptual layers; `item` holds each item as written (JSON) |
| file_notes, symbol_notes, regions | notes and regions with `sha256`, the hash of the text now (`current_sha256`) and `stale` |
| extra_files | concept and layer members that are not indexed, with their text |
| math_labels, math_aux, math_anchors, im_tags | equations and sections from the .tex files, numbers from the .aux, anchors.tsv, and the `[IM label]` tags found in the code |
| links | `[[name]]` references (kind `ref`) and backticked names that resolve (`auto`), source and target as stable ids; target NULL when unresolved |
| provenance | per item: model, prompt, version, date, input hashes, reviewer and date |
| facts | any producer's facts about any target: target, kind, payload JSON, source, produced_at, input sha256 (the knowledge files and the plugin today; SymPy results, coverage, review findings later) |
| search | FTS5 over every text: notes, regions, flows, math, file text, symbol signatures and docs |
| stale_items, unreviewed_items, functions_without_regions, unresolved_links | views for the audit |

Examples: `SELECT target FROM search WHERE search MATCH 'shift invert'`,
`SELECT * FROM functions_without_regions WHERE lines > 15`.

**One hash rule** (build-db, build, check, reanchor): a file note holds the sha256 of the file's
bytes (as the indexer stores it); a symbol note or a region holds the sha256 of its lines joined
with newlines, with or without a final newline; a symbol note may instead hold the index's
`code_hash` (the exact extent, by columns). Files are read as bytes without newline translation.

## Data for readability

`build-db` also stores three kinds of data that the page uses to make code easier to read. All of it
reaches the page through the knowledge database; the page reads nothing else. Code is in
`lantern/readability.py`, tables in `lantern/knowledge_schema.sql`, tests in `tests/test_readability.py`.

**Math symbol of a code identifier** (`symbol_math`, needs `--math`). The `\codemap{...}` tables of the
math notes (columns Symbol, Code, Type; `\filesec{path}{label}` names the file) say which code
identifier is which math symbol. One row per identifier of a row: `path` (the indexed file the section
names, found by exact path or by suffix, `src/` first), `identifier` as written (`opt.tol`, `a.kx`,
`NeutralOptions::ds`, `cb` for `cb[a][b]`), `short` (its last component), `code` (the whole `\code{...}`,
`domega_dkx(op, kx, ep)`), `math` (the LaTeX of the symbol; the page renders it), `symbol_cell`,
`meaning` (the Type column), `label`, `role`, `found`. Several symbols in a cell are paired with the
identifiers of the row one to one when the counts agree (after splitting a cell like `$u,v,w$; $\eta$` at
top-level commas), otherwise every identifier gets the whole cell (`paired` = 0). `role` is `primary`,
`related` (inside parentheses: a type or an option field) or `part` (an operand after `=` or a
product). Items that name no identifier (`"u"`, `\dots`, a suffix like `_s`) are listed in
`symbol_math_problems` with unreadable rows and files that are not indexed. `found` says whether the
identifier is in the file's text: `exact`, `member` (only the last component is, as `ds` for
`NeutralOptions::ds`), `companion` (in the file next to it, `foo.hpp` for `foo.cpp`), `none` (nowhere:
the note and the code disagree), `nofile`. The view `symbol_math_by_identifier` keeps one row per
(path, identifier), the primary row first; `symbol_math_unmatched` lists the `none` and `nofile` rows,
and `build-db` logs each of them.

**Glossary** (`docs/lantern/glossary.json`, optional). `{"format": 1, "terms": [...]}`. A term has `id`
(lowercase slug), `term`, `aliases` (strings, or `{"text", "case"}`), `case` (`fold`, the default, or
`exact`, for acronyms and for words that are common in ordinary text; an alias string takes the term's
case), `plain` (one plain sentence, no dashes), optional `label` (a label of `docs/math/anchors.tsv`) and
`symbol` (an indexed qualified name), `plural` (false to stop the automatic `s` or `es`), and a
`provenance` like every other knowledge item. `build-db` loads it into `glossary` and
`provenance` (kind `glossary`, target `glossary:<id>`), and writes `glossary_matches`
(target, field, term_id, offset_utf16, length_utf16, text) for every text field (`title`, `plain`,
`analogy`, `label`) of every knowledge item: project, concepts, flows, layers, file notes, symbol notes
and regions. Rules: whole words, and not part of an identifier or a file name (`floquet.cpp`,
`cs::floquet`, `src/floquet`); a space or hyphen in an alias matches any run of spaces and hyphens;
never inside a backtick code span, a `[[link]]` or a `$math$` span; the longest match wins an overlap;
only the first occurrence of each term per item is recorded (fields in the order above). Offsets count
UTF-16 code units, as the page's JavaScript does. `lantern check` validates the file (unique ids and
aliases, one-sentence definitions, labels and symbols that exist, provenance, no em or en dashes).

**Boilerplate spans** (`boilerplate`: path, start_line, end_line, kind, count), for folding. Computed from
each indexed file's text and its `statements` rows; deterministic; spans never overlap. Kinds:
`include` (a run of `#include` lines, or `import` lines in Python, with blank and comment-only lines
between them; count = include lines), `check` (statements that start with `check(`, `PetscCall...`,
`CHKERR...`, `PetscCheck...`, `ierr =`, and `if (ierr)`, `if (info != 0)` style blocks of at most 6 lines;
neighbours separated only by blank lines are one span; count = statements), `log` (`fprintf(stderr...)`,
`printf`, `std::cerr <<`, `PetscPrintf`, `warn...(` calls, and an `if (rank == 0)` whose body is only such
prints, as one span; Python prints to `sys.stderr` and `logging` calls; count = statements) and
`blank_comment` (runs of at least 2 blank or comment-only lines, block comments included; count =
lines). A file without `statements` rows is scanned line by line for prints.

## Re-attaching knowledge after lines move (lantern reanchor)

For each region whose sha256 no longer matches its lines, `reanchor` takes the old text from git
(the `--rev` revisions, else the file's recent history: the version whose lines hash to the stored
sha256) and finds it in the current file: when the file is the old one plus comment-only lines,
through that alignment; otherwise the exact text near the old place (inside the parent region's new
range), then the same text with added comment-only lines (such as `[IM]` tags). Comment lines that
end up between partition children go to the following child, so sections still tile their
function. File and symbol notes (symbols need `--index`) get their hash refreshed when only comment
lines were added. Line citations `[[path:a-b]]` (in every text field, flow labels included) are never moved. Each has its
own record, `provenance.inputs` `"cite:<path>:<a>-<b>"`: the sha256 of the cited lines with one line of
context each side (a marker stands for the missing neighbour at the file's start and end) and of the cited
lines alone, and how many places in the file match each, written by `lantern stamp` for every citation
without one (run it right after writing or editing citations; it logs a citation whose lines with their
neighbours occur more than once, with the other places, and an existing record that no longer matches its
lines). A citation passes only when its lines with their neighbours occurred once when recorded and occur
once now, at the cited lines. Anything else (moved, deleted or changed code, repeated text, no record) is
reported by `reanchor` and `check` with the reason; the agent checks it, edits the citation (or, when it
is still right, deletes its record) and runs stamp. A place is suggested only while the item's text is what
it was at the last stamp and the record was taken as the citation's own then: once the text was edited, a
record at a range may be another citation's, so the agent is told to check against the file.
A record counts as its citation's own only when the item's text is what it was at the last stamp and stamp
took it as its own then (`"cite-text"`, `"cite-own"`), or when the cited file is byte for byte what it was
at the last stamp (`"cite-file:<path>"`) and the record was ok then (`"cite-ok"`): the record is then
what stamp would record now. Records of an item stamped by an earlier lantern (no `"cite-own"`) are
reported once: the agent checks each citation, deletes the record and runs stamp. When both the text and the file changed, a record at a range may be
another citation's, so it is reported until the agent checks the citation and deletes the record.
`reanchor` refreshing a note's own hash keeps every other input. A path
counts as cited when it is a tracked file or looks like one, so `[[sec:2]]` is a label. stamp does not
record a citation of an item that still holds an earlier `file:<path>` record that differs from the file
now (it reports it: check the citation, remove that record, stamp again), and drops such records once that
item's citations of the file are recorded (never from an item that does not cite the file). A note's own sha256 refresh is separate.
What cannot be re-attached is listed and left unchanged.

Every command that takes `--knowledge` (`checks`, `packs`, `fill-regions`, `stamp`, `check`,
`reanchor`, `build-db`) stops unless it is an existing directory holding knowledge files (`project.json`,
`concepts.json`, `layers.json` or `files/`); `crosscheck` stops on knowledge without written text and
`audit-sample` on knowledge without written notes, so a wrong path never reads as a pass.

## Input package (lantern prepare)

`lantern prepare` writes the input package of the knowledge agent (phase 1 of section 7 of
docs/knowledge-agent-instructions.md): everything that can be produced without judgement, from the
index, git and the repository's files. The repository is only read: `--out` may not be the repository or a
directory that holds it, and a non-empty `--out` must already be a package (its MANIFEST.json has format
`lantern-prepare`), since prepare replaces the package's parts. An `--out` inside the repository is refused
unless `[paths] exclude` covers it, and any folder of the repository holding a lantern-prepare
MANIFEST.json is never read as input (by `prepare` or `index`). `--index` may name the package's own
`index.sqlite`; it is read before the package is cleaned. Prepare stops when the compile database names
none of the repository's C and C++ source files (paths from another checkout, say) and warns when it
names fewer than half.

    bin/lantern prepare ~/Developer/myproject --config ~/Developer/myproject/docs/lantern/lantern.toml --out pkg
    bin/lantern prepare ~/Developer/myproject --out pkg2 --since pkg      # what changed since pkg

| Part | Contents |
| --- | --- |
| `MANIFEST.json` | per part: what it is, the steps that read it, input hashes, output hashes (sha256 per file); the commit, files differing from it, whether the clone is shallow; tool versions; timings; `later` lists `packs/` until `lantern packs` has run, which adds the part `packs`; with `--since`, the parts changed, the stale items (changed, added and removed files, the files that include, call or use them or that they use, one level, hubs and tests included, and the test cases that reach them) and the steps to rerun |
| `index.sqlite`, `index.log` | the index database and the full log of the run (every warning). `--index <db>` reuses a database that holds HEAD with the files as they are now; `--since` reuses the old package's when files, config and compile commands are unchanged |
| `skeleton/` | `inventory.json` (per file: language, lines, module, folder, class code/test/generated (a generated file carries `generated_marker`, the file:line of its marker, and `generated_rule`), sha256, symbol counts, build targets, first sentence of the leading comment after any licence paragraph (a comment block is split at empty comment lines; only the licence paragraph is skipped, with its lines)), `declarations.jsonl`, `deps.json` (module and folder edges by kind, strongly connected components, include cycles between files), `entry_points.json` and `runpaths/` (call tree in call-site order from each `main`, configured entry point and Python main block; repeated subtrees and large subtrees marked), `types_crossing.json`, `missing_edges.jsonl` (functions used as values, callables stored in fields, registration calls), `long_functions.txt` (statement outlines), `labels.jsonl` (comments starting with a label such as TODO or NOTE: path, line, label, text) |
| `build/build.json` | from the build tree (the compile commands' directory or `[prepare] build_dir`): CMake File API targets with sources, dependencies and artifacts (when a reply exists; otherwise the status says how to get one), CTest tests with labels and their targets, generated headers with their templates, indexed sources without a compile command |
| `docs/` | `documents.json` (kind, dates, authority), `sections.jsonl` (anchor, title, level, lines, date by git blame), `mentions.jsonl` (every file path and code name a document mentions, by line and section), `paths.json` and `names.json` (each with whether and how it resolves: file, folder, suffix, qualified name, name, external, label, or not), `labels.jsonl` (LaTeX labels; equations with their text and row), `symbol_tables.jsonl` (the `[math] anchors_file`), `code_tags.jsonl` (code comment lines that name a label), `records.json` (id, title, date, status, files and symbols named) |
| `history/` | `commits.jsonl` (hash, date, subject, body, merge and mass flags), `files.json` (per file: commits without mass commits, the records and documents naming it), `summary.json` |
| `tests/` | `cases.jsonl` (name, tags, lines, functions called, files reached, reference files named, the symbols the test macro generates), `summary.json` |
| `evidence/` | `hubs.json`, `file_graph.jsonl` (weighted, hubs and tests removed, coupling added), `clusters.json` (Louvain, with module and folder agreement, coupling and tests inside, modules split across clusters), `coupling.jsonl`, `cocoverage.jsonl`, `centrality_functions.jsonl` (PageRank on calls) and `centrality_files.json` (ranked by the summed PageRank of the functions a file defines or declares, then by PageRank on the file graph, so headers of macros or forward declarations do not lead), fan-in and fan-out, reachability from production entry points; code ranks before generated and test code |
| `digest/digest.md` | ranked summary capped near `[prepare] digest_tokens`, each section naming its data (one digest for steps 2 to 9) |
| `stats.json`, `estimate.json` | project statistics; items and estimated tokens per step |
| `checks/checks.json` | the fixed thresholds, edge weights and commands of `lantern checks`, with the sha256 of `lantern/prepare/checks.py`; a check warns when the code or thresholds differ from those the package was prepared with |

Every file except MANIFEST.json and index.log is deterministic: the same inputs give byte-identical outputs
(keys sorted, no times). index.sqlite holds the time it was made; MANIFEST.json gives a content hash for it.
Records are found without configuration when three or more documents of one folder carry distinct ids at
the start of their file names (`0007-use-x.md`); `[prepare] records` names them otherwise. Rename
history is not followed. A build tree is only read, never configured.

Scripts give evidence, the agent verifies: every choice `prepare`, `packs` and `checks` make for the agent
names its rule and the file:line or ids it rests on. Declarations carry their comment evidence (`comment`:
kind `doc-form`, `plain` or `none`, the file and lines of the comment, its first line, taken from the
declaration's first line or from the declaration elsewhere, such as a header prototype, that holds the
doc comment); the inventory gives why each file got its class (`class_why`: the test pattern that matched,
the generated marker, or neither) and the lines of
each file's leading comment and the comments passed over (`comments_skipped`: licence notices,
directives); mass commits carry `mass_why`; hubs list `used_by` and `uses`; document names and paths list
where they are mentioned (`at`, doc:line); groups exempt from gate 3 carry the rule and their files; the
round trip key lists what was left out of each file (include guards) and what was scrubbed; matched call
claims carry their evidence with the call site; a pack lists every entry it cut by id.

## Context packs (lantern packs)

Phase 2 of section 7 of docs/knowledge-agent-instructions.md, run on a package after step 9:

    bin/lantern packs pkg --pilot --pack-tokens 15000 --files src/a.cpp,src/b.hpp     # step 9: packs/pilot-15000/
    bin/lantern packs pkg --knowledge <repo>/docs/lantern --style work/09-style-card.md --pack-tokens 15000

One pack per batch of files, `packs/<run>/batch-NNN.md`, at most `--pack-tokens` tokens (characters / 4)
for the whole batch: the style card and the list of files (language, lines, centrality rank, sha256, leading
comment) are never cut; then per file its concept (with the titles above it) and layer, declarations,
callers and callees in other files, math references (code lines citing a label, with the equation's text;
symbol table rows), document references (section, date, line), test cases that reach it, and history. The
files' text is not in the pack: a worker reads the files the pack lists and checks their sha256.

- **Batches.** With `--knowledge`: groups (concepts without children) in tree order, joined while the batch's
  entries fit `--pack-tokens` with nothing cut and the batch has at most `--batch-files` (20) files; a group
  that does not fit one pack is split by tokens, so only a file larger than a pack alone is cut; files in
  centrality order; batches
  in the order of their most central file. Files in no group form the last batches. With `--pilot`: the
  files given, in that order, split the same way by tokens (at most 20 per batch), in `packs/pilot-<N>/` so pilots of two sizes sit side by side.
- **Ranking for the cut.** Tier 1: concept, layer, declarations (fields, enumerators and namespaces are tier
  3). Tier 2: callers and callees (eight per symbol; the rest tier 3), math and document references, the
  last three commits of the 5 percent most central files. Tier 3: the rest. Entries are taken in the order
  (tier, the file's centrality rank, their order in the file) while they fit; `packs/index.json` counts what
  was cut per section, and the Cut section at the end of the pack lists every cut entry by id (a declaration's
  key, a symbol name, a label, doc:line, a commit hash) with the data file it comes from, so a worker can
  fetch it; that list may take the pack a few tokens past its size.
- `packs/index.json` records each run (pack size, style card and knowledge hashes, batches with files,
  tokens and cuts); MANIFEST.json gets the part `packs`. With `--knowledge`, `packs/digest/10.md` to
  `16.md` are the digests of steps 10 to 16 (batches with public symbols, the most central files,
  kernels and long functions, reference files, the commands and thresholds of the checks). A new
  `lantern prepare` into the package removes `packs/`. Outputs are deterministic.

## Deterministic knowledge generation (lantern generate)

`lantern generate` drives knowledge creation from a `lantern prepare` package without open-ended
agent exploration or manual intervention. Lantern owns all graph analysis, slicing, batching,
caching and validation (`lantern/generate/`); the LLM is polled only through stateless, tool-less
queries with strict JSON schemas and at most one targeted repair call on a validation failure.

The user chooses the depth (`--level`) and optional scope (`--only`) instead of an arbitrary budget:

| Level | What it writes | Query shape |
| --- | --- | --- |
| `0` | Deterministic baseline: cluster concept tree, SCC topological layers, folder summaries, file notes from leading comments, symbol notes extracted from doc comments, C++ auto regions (`fill-regions`) | 0 LLM calls |
| `1` | Conceptual and architectural map: `project.json`, `concepts.json` + flows, `layers.json`, `folders.json`, `glossary.json` | 4 fixed queries (O(1) in repo size) |
| `2` | Level 1 + file notes (`files/<path>.json`) | 1 batch query per concept group |
| `3` | Level 1 + file and public-symbol notes in one pass (`--skip-documented` keeps extracted doc comments) | 1 batch query per concept group |
| `4` | Level 3 + code-block region ladders for long C/C++ and Python functions using deterministic pre-sliced section tiles | 1 batch query per group of long functions |

Scope selectors (`--only`, comma-separated): `all`, `core` (non-test, non-generated), `stale`
(changed, added and 1-hop dependent files from `lantern prepare --since` plus hash-mismatched or
unwritten notes; skips Level 1 when structure did not change), `top:N%` or `top:N` (by call-graph
centrality), `concept:<id>`, `layer:<id>`, or path globs (`src/solvers/**`).

**Four-regime file evidence & separate summarizer.** Before Level 1 builds the concept tree,
Lantern pairs matching headers and implementations into integer-indexed file atoms and classifies
every file deterministically into one of four evidence regimes (all thresholds configurable under
`[generate]` in `lantern.toml` or via CLI flags):

- `small` (`code_lines <= small_file_lines`, default 80): full file text.
- `documented` (prose leading comment plus `doc_symbol_ratio >= 0.5` or `doc_comment_ratio >= 0.20`):
  comments and public symbol signatures only (no function bodies).
- `opaque` (larger, sparsely documented files): start + end + stratified interior symbol/window
  slices sized sublinearly as `min(sample_max_lines, sample_base_lines + int(sample_sqrt_coeff * sqrt(lines)))`
  (defaults: base 30, coeff 3.0, max 140, `sample_strata = 3`).
- `multi_role` (files whose defined functions split into disconnected internal groups called by
  multiple distinct clusters): signatures, per-function caller clusters and sampled code, flagged so
  mixed utility files are described honestly rather than forced into one fictional role.

A fast or local summarizer turns those evidence packets into compact file descriptors (`--no-descriptors`
skips this step). `--summarizer-backend`, `--summarizer-model` and `--summarizer-base-url` let you
run a dedicated local model (e.g. Ollama or vLLM via `openai-compat`) for descriptors while keeping
a stronger model for the Level 1 adjudicator.

**Atom-ID and band-ID expansion.** Direct Level 1 (`<= --map-reduce-threshold`, default 250 files)
assigns integer `atom_ids` (treating Louvain clusters as hints rather than cages); larger repos use
a 2-step map-reduce where clusters may semantically split into multiple sub-cards by `atom_ids`.
`layers_folders` always maps SCC `band_ids` rather than raw file paths, and Lantern expands IDs back
to exact file paths deterministically.

**Design scope & assumptions.** Lantern targets codebases that compile or parse cleanly (C, C++,
Python) and where most source files group cohesive code (or are recognizable multi-role utility
files); generated and vendored trees are excluded via `lantern.toml`. Multi-role files are flagged
rather than split across multiple concept boxes.

`--dry-run` (optionally `--json`) prints the exact query counts, file regimes, active settings,
cache hits and estimated input tokens before making any LLM call. Responses are cached by content
hash under `.lantern-cache/llm/` (override with `--cache`), human-reviewed items
(`provenance.reviewed`) are never overwritten, and `--audit N` runs a bounded stateless check of up
to `N` notes against their exact source lines. Backends: `claude-cli` (single-shot `--tools ""`),
`anthropic-api`, `openai-compat` (OpenAI, Ollama, vLLM), `gemini-api`, or `cmd` (`--backend-cmd`,
JSON on stdin -> JSON on stdout).

**Plain-English rewrite (`lantern plain`, `--plain`).** `lantern plain <knowledge>` runs an LLM pass that
rewrites jargon-heavy knowledge prose into clearer plain English while preserving `[[links]]`, math, and
human-reviewed items. Passing `--plain` to `lantern generate` or `lantern run` runs this pass automatically
(after `fill-regions` and before `build-db` in `lantern run`).

**Chunked folder builds (`lantern build --dir <outdir>`).** For large codebases where a single HTML
file becomes heavy, `--dir <outdir>` writes a lightweight `index.html` plus `data/*.js` chunks
(views, files and rendered math buckets) loaded on demand via `<script>` tags, working offline over
`file://` with no server.

## Checks (lantern checks)

The fixed checks the knowledge agent runs on its own outputs (sections 6.2, 8 and 11 item 2 of the
instructions). Thresholds, weights and formulas are code (`THRESHOLDS` in lantern/prepare/checks.py),
copied with the module's hash into `checks/checks.json` by `lantern prepare`. Each prints a JSON result
(`pass`, per gate its items, open misses, recorded findings and numbers) and exits 0 or 1.

| Check | Step | Inputs |
| --- | --- | --- |
| `concepts` | 6, gates 1 to 4 and the description rule of gate 5 | `--knowledge`, `--added-edges` (JSON rows {from, to}: paths or qualified names) |
| `roundtrip-sample`, `roundtrip-score` | 6, gate 5 | `--knowledge --seed --dir [--goldfish-files 50]` (one `goldfish-NNN.json` per batch, the groups repeated in each; one goldfish per batch); then `--key <dir>/key.json --answers a1.json,a2.json,...` (JSON {file id: group id}, merged) |
| `coverage` | 10 | `--knowledge`, `--only` (the files processed within the budget) |
| `crosscheck` | 13 | `--knowledge`, `--sections` (JSON rows {doc, anchor, kind, no_code} of step 4b), `--added-edges` |
| `audit-sample`, `audit-score` | 14 | `--knowledge --seed [--verified]` (a key that names no written note is an error); then `--sample <audit-sample result> --verdicts` (JSON {note id: correct or error}) and `--claims` (JSON {path: [{claim, stated}]}): it fails when a sampled id has no verdict, a verdict names an id outside the sample, fewer than the minimum are judged, or a two-sided file has no claims |
| `questions`, `questions-score` | 15 | `--seed [--inputs]` (JSON rows {key, path, line} of step 2); then `--questions <result> --answers` |

`--findings` (a JSON list of miss ids, or {id: reason}) records misses as findings about the project: a
gate passes when every miss is fixed or recorded and the recorded ones are at most max(1, floor(2 percent))
of the items the gate checks.

Where the instructions leave a formula open, the checks read it as follows:

- **Groups and the root.** A group is a concept without children. One top concept is the root; with
  several, the size gate reports it (`size:roots`) and an implicit root above them counts for the 2 to 9
  children and for depth (its children are at depth 1; at most 4).
- **Conductance.** An undirected graph of the indexed files without utility hubs (tests kept): 1.0 per call,
  0.5 per include, 0.25 per use of a type, plus change coupling 0.5 x the pair's shared commit share
  (commits changing both divided by the changes of the less changed file). Conductance = weight leaving the
  group / min(volume of the group, volume of the rest), volume = sum of weighted degrees; groups of one or
  two files are exempt; it fails at 0.5 or more. Groups of test files only, and side groups (a concept on
  the way to the root has `side: true`, or most of the group's files sit in layers with `side`), are
  measured the same way but reported apart (`exempt_test_and_side`) and do not gate: they are tied to the
  code they exercise by design.
- **Flow evidence.** A flow has evidence when a call, include or use joins the files of its two ends
  (each end's subtree, without the files both hold) in either direction, or an added edge does. A flow
  with an end that holds no indexed file (inputs, outputs) is listed as unchecked, not as a miss. Traffic
  between siblings uses the same graph without coupling; among the n(n-1)/2 pairs of one parent's
  children, the ceil(10 percent) with the most traffic (ties included, traffic above 0) need a flow
  between any concepts of their two subtrees, in either direction. Direction is reported per flow (counts
  of calls, includes and uses each way), not gated.
- **Descriptions.** A folder counts when written with a slash or as code; a namespace when written as
  code or followed by `::`; files and symbols are indexed paths and qualified names written as code or
  shaped like code (`::`, `_`, an inner capital); at most three.
- **Round trip.** The sample is 200 files (all, if fewer) placed in exactly one group, drawn with `--seed`.
  The goldfish gets the groups (id, title, description, titles above) and per anonymous file its language,
  leading comment (licence notices skipped), declarations (kind, qualified name, signature, doc; include
  guard macros left out; prototypes and extern declarations of symbols defined in another file, with the
  comment above them) and test case names. A file with none of these is left out of the sample and listed
  in key.json (`left_out_no_evidence`). Repository paths, folders and module names are replaced as whole
  path tokens only, case-sensitive: a name with `/` or `.` as a token (also in its include-guard form), a
  bare folder or module name only where a path starts with it or quoted, never inside a word or as a plain
  English word; key.json lists per file what was replaced (`scrubbed`). A file's folder matches its group
  when it is the most common folder among the group's files.
- **Citations.** One resolver (lantern/citations.py) serves `lantern check`, `build-db`, the page and
  these checks. `[[name]]` resolves to a qualified name defined in one file, a partly qualified name
  (`Class::method`) that is the end of exactly one qualified name, `name@path`, a test case's name, or a
  concept, layer, folder, file or label; `path:a-b`, `calls:`, `called-by:`, `eq:`, `doc:path#anchor`
  (the sections of docs/sections.jsonl), `record:` and `commit:` are checked against the package. A plain
  name is a miss (the page still links it when one documented symbol has it). A line citation in a symbol note must overlap that
  symbol's extent when it cites the symbol's file. The existence ratio is resolved / all `[[...]]`.
- **Call claims.** A symbol note speaks for its symbol, a region for its innermost enclosing function, a
  file note for the file's functions; a claim elsewhere, or on Python code that the index lacks, is listed
  as unchecked. A claim needs a qualified name (a plain name is a miss that asks for one). It holds on a call
  in the index, or virtually: the caller calls a base method that the other end overrides (the evidence
  says "virtual: A calls B at file:line, which C overrides"). Reach, run paths, test reach, co-coverage and
  `--since` follow the same base-to-override edges, marked virtual; the questions show them only as evidence.
- **Generated text.** Regions with kind `auto` or provenance `generated_by` "lantern ..." (what
  `fill-regions` writes) are never counted: crosscheck, coverage and the audit skip them.
- **Identifiers outside citations.** Outside `[[...]]`, backticks and `$math$`: a word with `::`, `_`, a dot
  or an inner capital that equals an indexed qualified name, the end (with `::`) of exactly one, or
  (without a dot) an indexed name.
- **Math.** Each symbol of the anchors table (comma separated, notes in parentheses dropped) occurs in the
  text of the file its row names; every label a code line cites is a label of the notes.
- **Coverage.** Every indexed file needs a note; public symbols: in C and C++ functions, classes, structs,
  unions, enums and namespace variables declared or defined in a header, fields and enumerators only when
  a documentation comment form of the file type documents them (`///`, `/** */`; a plain comment does not
  count, and each such field is listed as `plain_comment_not_counted` with its file:line and the comment's
  lines), macros used in another file; in Python module-level functions and classes and methods of
  public classes, without a leading underscore; entry points always; test files only their test cases,
  keyed by the case name (`name` or `name@path`). Functions are grouped by qualified name across files:
  one note serves the overload set (listed under its non-deleted definition; `overload_sets_across_files`),
  and functions declared `= delete` need none (`deleted_left_out`); a citation of a method set resolves
  without `@path`. The `regions` gate applies step 11: a function of more than 15 code lines needs a
  written function region with written sections; in C and Python every function needs a function region;
  each miss is listed with file:line, its code lines and why. Test case notes take their lines from
  tests/cases.jsonl (for `stamp`, staleness and the audit).
- **Audit.** Written notes are file, symbol and region notes with text, generated regions left out; when
  any carries `provenance.verified` (or is in `--verified`), only those. `--verified` takes ids
  (`file:<path>`, `symbol:<qualified name>@<path>`, `region:<path>:<a>-<b>`) or the keys as written in
  the knowledge files (a file's path, a symbol note's key); any key that names no written note is an error. The sample is max(30, ceil(5 percent)); the
  two-sided check takes the ceil(2 percent) most central files and a random ceil(3 percent) of the rest.
  Both rates are needed to pass.
- **Questions.** Five kinds take turns (caller, document, equation, input, test); a kind without a source
  is skipped and listed. Each question lists every id that answers it; an answer counts when, without
  backticks, `@path` and `()`, it equals one of them, or is a partly qualified name (with `::` or `.`)
  that ends exactly one qualified name of the index and that name is accepted. Symbols a test macro
  generates (gtest's `*_Test` classes, `TestBody`) go by their test case's name in questions, packs and
  declarations. A test question's answers are the cases that call the function directly; cases that reach it
  only through a virtual call are listed as evidence (`through_virtual_calls_not_accepted`), not accepted.
- **Document coverage** needs `--sections`; without it crosscheck lists the gate under `not_run` and the
  other gates decide the result.

## Configuration: lantern.toml

Read from `--config`, else `<repo>/lantern.toml`, else `<repo>/docs/lantern/lantern.toml`, else the knowledge
directory's `lantern.toml`, else defaults. Every command that reads it (`index`, `prepare`, `build-db`, `check`,
`fill-regions`) takes `--config` and uses this one lookup. Every key is optional.

    [project]
    name = "vesuvius"                       # default: the directory name

    [index]
    languages = ["cpp", "python"]           # cpp, c, python, typescript, javascript, rust
    indexer = "auto"                        # auto | scip-clang | libclang
    compdb = "build/compile_commands.json"  # relative to the repo; --compdb overrides
    extra_args = []                         # appended to every compile command (libclang)
    llvm_prefix = "/opt/homebrew/opt/llvm"
    scip_clang = "scip-clang"
    jobs = 0                                # 0 = number of CPUs

    [index.python]                          # optional, per language: index only these files of it
    paths = ["tools/*.py", "tests/reference/*.py"]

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

    [conventions]                           # project names Lantern cannot know; each extends the defaults
    libraries = { "Boost" = "^boost/" }     # display name -> regex on an <include> path
    check_calls = ["MY_CHECK\\w*"]          # error-check calls folded as boilerplate (regex alternatives)
    log_calls = ["my_log\\w*"]              # logging calls folded as boilerplate

    comment_labels = { DECISION = "a design decision" }  # comment labels added (lantern/data/comments.toml)

    [conventions.comments.mylang]           # a comment type added, or one of lantern/data/comments.toml
    extensions = ["ml", "mli"]              #   overridden by name; fields as in that file
    line = ["--"]
    block = [["(*", "*)"]]
    nest = true

    [math]                                  # the LaTeX conventions of the math notes (defaults shown; without
                                            # [math] no code tag is read and no PDF is linked)
    file_macro = "filesec"                  # \filesec{path}{label} starts the notes of one source file
    map_macro = "codemap"                   # \codemap{rows} maps symbols of that file to the notes
    code_macro = "code"                     # \code{name} marks code inside a cell
    macros_file = "macros.tex"              # macro definitions, shown with the math
    anchors_file = "anchors.tsv"            # label, symbols, file, note per line
    skip_files = ["macros.tex"]             # .tex files that hold no notes
    prefer_paths = []                       # when a file section's path matches several files, these first
    code_tag = ""                           # e.g. "IM": [IM label] in a code comment names the equation the line implements
    pdf = ""                                # the notes PDF, relative to --math, that the page links to

    [prepare]                               # lantern prepare (defaults in lantern/prepare/util.py DEFAULTS)
    documents = ["*.md", "*.rst", "*.tex", "README", "README.txt", ...]  # files read as documents (no other *.txt)
    documents_exclude = ["CMakeLists.txt", "LICENSE*", ...]
    authority = []                          # document globs in order of authority, first is highest
    records = []                            # record globs (decisions, reviews); empty: found by file name ids
    record_pattern = "^(\\d{3,})[-_ .]"       # the id at the start of a record's file name
    code_macros = ["texttt", "lstinline"]   # LaTeX macros whose arguments are code (with [math] code_macro)
    external_prefixes = ["std::"]           # names of other libraries: reported as external, not as drift
    section_dates = true                    # date sections by git blame
    mass_commit_files = 50                  # a mass commit touches more than min(this, max(20, the fraction
    mass_commit_fraction = 0.2              #   below x the tracked files)) files; summary.json states the limit
    tests = ["test/**", "tests/**", "**/testing/**", "*_test.*", "test_*.*", "*testutil*", "*test_helper*", ...]  # test files and their helpers
    test_macros = ["TEST_CASE", "TEST", "TEST_F", "BOOST_AUTO_TEST_CASE", ...]  # where a C/C++ case starts
    entry_points = []                       # qualified names of extra entry points (framework callbacks)
    runpath_depth = 4                       # call tree depth from each entry point
    long_function_lines = 80                # functions at least this long get an outline
    registration_calls = ["register\\w*", "\\w*SetFunction", "connect", ...]  # callbacks registered (regex)
    edge_weights = { calls = 1.0, includes = 0.5, uses = 0.25, coupling = 0.5 }
    hubs = []                               # files always treated as utility hubs
    not_hubs = []                           # files never treated as hubs
    hub_fan_in_fraction = 0.25              # a hub is used by this fraction of the non-test files,
    hub_min_fan_in = 6                      #   by at least this many,
    hub_max_fan_out = 3                     #   and uses at most this many
    coupling_min = 2                        # shared commits for a coupled pair
    build_dir = ""                          # CMake build tree; default: the directory of the compile commands
    digest_tokens = 20000                   # cap of digest/digest.md (tokens = characters / 4)

    [generate]                              # lantern generate (defaults in lantern/generate/settings.py)
    small_file_lines = 80                   # code_lines <= this: 'small' regime (full file text)
    doc_symbol_ratio = 0.5                  # documented symbols fraction for 'documented' regime
    doc_comment_ratio = 0.20                # comment/code line ratio for 'documented' regime
    doc_verify_lines = 30                   # code verification lines appended to documented-file packets
    sample_base_lines = 30                  # opaque sampling: min(max, base + int(coeff * sqrt(lines)))
    sample_sqrt_coeff = 3.0
    sample_max_lines = 140
    sample_strata = 3                       # interior positional bands sampled in opaque files
    multi_role_min_funcs = 4                # minimum defined functions to test for grab-bag cohesion
    multi_role_min_caller_clusters = 3      # distinct external caller clusters to flag 'multi_role'
    map_reduce_threshold = 250              # > this many core atoms uses top-down multi-stage map-reduce
    reduce_max_cards = 80                   # max cards per area for flat-leaf reduce (otherwise recurses)
    reduce_batch_cards = 35                 # max cards per Pass 2 classification batch
    reduce_batch_tokens = 10000             # token cap per Pass 2 classification batch
    skeleton_max_tokens = 16000             # token cap for Pass 1 skeleton overview (coarsens via Louvain above)
    leaf_max_files = 40                     # max files per leaf concept (Gate 2 limit)
    llm_context_tokens = 0                  # > 0 auto-scales batch/skeleton/output budgets to fit small context windows
    use_descriptors = true                  # run fast/local summarizer before Level 1 adjudication
    summarizer_backend = ""                 # e.g. "agy-cli" or "openai-compat"; empty = main backend
    summarizer_model = ""
    summarizer_base_url = ""                # e.g. "http://localhost:11434/v1"

Nothing about a particular project is built into Lantern. Defaults cover common forms (well-known
libraries such as MPI or PETSc, generic check and log calls); a namespace that holds at least half of
the project's symbols is found from the index and left out of generated titles; an `<include>` that
names one of the project's files counts as the project's own.

Globs: `*` stays inside one directory, `**` crosses directories, a pattern without `/` matches
the file name anywhere. Files come from `git ls-files` (tracked plus untracked, not ignored).

## Comments by file type

Every reader of comments (the doc comment fallback of the libclang backend, a file's leading comment
and its licence skip, include guards, `reanchor`, readability's comment runs, `fill-regions`, the
code tags, labels and line counts of `prepare`) uses one table shipped as data,
lantern/data/comments.toml, keyed by extension and exact file name. Per type it gives line markers
(anywhere, only as a line's first text, or only in column 1), block open and close pairs (some only on
lines of their own) and whether they nest, documentation forms (`///`, `/** */`, docstrings, ...),
directive prefixes (`NOLINT`, `clang-format`, `# type: ignore`, `eslint-disable`, `go:build`, SPDX
lines, ...) that are instructions to a tool rather than prose, whether `#` lines are C preprocessor
lines, and the indexer languages and `#!` interpreters that select it. About 70 types cover programming
and query languages, markup and stylesheets, templates, and data, build and configuration files.

- A file of a type not in the table gets no comment handling (never C rules by default).
- An extension several types claim (`.m`, `.pl`, `.v`, `.fs`, `.cls`, `.inc`) is decided by the
  indexer's language (in `prepare`, a file the C/C++ indexer parsed, such as an included `.inc`, counts
  as C++), then by the `#!` line; otherwise the file gets no comment handling.
- Plain `.json` has no comments; `.jsonc`, `.json5`, `tsconfig.json` and `jsconfig.json` take `//` and
  `/* */`.
- reStructuredText has no entry: a `..` line is a comment or a directive by what follows it.
- `[conventions.comments.<type>]` in lantern.toml adds a type or overrides fields of one; an extension or
  name it lists belongs to that type alone.

The same file holds a vocabulary of comment labels with their usual meaning (TODO, FIXME, BUG, HACK,
XXX, NOTE, WARNING, DEPRECATED, RATIONALE, INVARIANT and about 60 more); `[conventions] comment_labels =
{ LABEL = "meaning" }` adds or redefines labels. `prepare` records every comment that starts with a label
in `skeleton/labels.jsonl` (path, line, label, text) and counts them in the digest; nothing else uses them.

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
of the index (`plugin_facts` in the knowledge database, and into its generic `facts` table as
`symbol:` or `file:` targets) and show on the symbol's detail panel of `lantern serve`. `tests/sample/lantern_plugin.py` is a minimal example.
No vesuvius plugin exists yet.

## Schema

`lantern/schema.sql` is the reference for the index database (`lantern/knowledge_schema.sql` for
what the knowledge database adds). Lines and columns are 1-based, end column exclusive, columns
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
| statements | one row per statement of each function body (libclang): lines, kind (for, range_for, while, if, else, switch, case, try, catch, return, throw, decl, assign, call, macro, ...), parent statement, parts as JSON; used for the standard-form notes |
| facts | plugin output |
| plain_names, explainers, annotations, flowcharts | empty for now; keyed by symbol key plus code hash (or anchor hash) so they survive re-indexing and can be flagged stale |

Only symbols declared in the stored files are kept; references to the standard library or to
excluded directories are dropped. Function parameters and local variables are not symbols.

## Indexer backends

All produce the same records (`lantern/model.py`) and share the loader (`lantern/index.py`).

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
* `lantern/backends/python_backend.py` (languages = ["python"]): the standard library `ast`
  module, deterministic. Functions, classes and methods are symbols (key `py:<path>:<qualname>`,
  qualified name `<file stem>.<qualname>`); calls, uses and inheritance are resolved within the
  indexed files (local and enclosing definitions, `import x`, `from x import y as z`, relative
  imports, `self.method`, `Class.member`); imports of indexed modules are `includes` between
  files. Function and method bodies also populate `statements` (`for`, `while`, `if`, `else`, `try`,
  `catch`, `with`, `switch`, `case`, `return`, `throw`, `assert`, `assign`, `call`, `decl`). Calls
  through other objects are not resolved.
* `lantern/backends/ts_backend.py` (languages = ["typescript", "javascript"]): stdlib-only
  deterministic tokenizer/parser covering `.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, and
  `.cjs`. Extracts functions, arrow functions, classes, constructors, methods, interfaces, type
  aliases, enums, namespaces, JSDoc comments, ES module and CommonJS `require` imports (including
  `.js` -> `.ts`/`.tsx` ESM resolution), cross-file calls, type uses, inheritance, and control-flow
  `statements` for `fill-regions` and Level 4 region slicing.
* `lantern/backends/rust/` (languages = ["rust"]): stdlib-only deterministic Rust and Cargo
  workspace indexer. Resolves Cargo targets, module trees, `pub use` re-exports, traits, impls,
  method and macro calls, test scopes, external crate dependencies, and structured `statements`.

## Roadmap

1. Done: index, cross-references, config, plugin hook.
2. Done: the generated page with conceptual layers (the knowledge files), Graphviz diagrams, plain
   explanations with stale flags, and the math from the notes. Then the structure view (layers,
   layer breaks), the navigation guide and semantic zoom.
3. Anchored flowcharts per function: nodes tied to line ranges, shown beside the code, marked stale
   when the symbol's code hash changes.
3a. Done: the knowledge files in the project repo with provenance, the knowledge database
   (build-db) that the page is rendered from, `check`, `reanchor`, and Python indexing.
4. Sofia Flow (C++ and Python) as the second project, with its own docs/lantern.
5. Later: more languages through indexer hooks (scip-typescript, ...), diffs between two indexed
   commits.
