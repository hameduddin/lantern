# Knowledge pipeline: plan, partly built

Status (2026-12-03): written down so the approach is not lost. Built since: the knowledge files in
the project repo with provenance, the knowledge database (`lantern build-db`) that the page is
rendered from, `lantern check`, `lantern reanchor` and Python indexing (see "What must exist now"
and "Sofia Flow readiness"). The generator (skills, context packs, `lantern generate`) is not built. Do not generalize yet. The order
is: make Lantern excellent for vesuvius, then for Sofia Flow, and only then generalize (first to
other scientific software), using what the two cases teach.

## The pipeline

```
code + docs + math notes         -> index script           -> index database (rebuildable)
index database + inputs          -> generate (LLM + skills) -> knowledge files (in the project repo)
index database + knowledge files -> build-db               -> knowledge database (SQLite)
knowledge database               -> render                 -> one self-contained HTML file
```

- The HTML is rendered from the knowledge database only. Rendering needs no LLM and takes seconds.
- Knowledge files are the curated source, versioned with the code they describe (vesuvius:
  `docs/lantern/`, split per source file plus concepts.json and layers.json). Databases are
  generated and stay out of git.
- Two SQLite databases: the index (automatic) and the knowledge database (index plus knowledge,
  with full-text search, queryable for staleness, coverage and so on). SQLite, not Postgres:
  single user, offline, small.

## Inputs

Sources (versioned in the project repo):
- the codebase; documentation and help files (README, docs/, run-file key tables);
- the companion math notes (docs/math/*.tex, macros.tex, anchors.tsv);
- the SymPy check scripts (docs/math/sympy), indexed like code: which labels each check covers,
  and their text for display;
- the test suite (which tests exist, what they call);
- the existing knowledge files.

Facts produced by deterministic scripts (regenerated, not versioned):
- the index database; SymPy results per label; test coverage per function and line; micro test
  outputs; the [IM] tag table (check_tags.py, trace_table.py).

Per user, local only: the interaction log.

## Scripts (deterministic, no LLM)

- Index the code (libclang now, SCIP later), including statements for standard-form line notes.
- Build one context pack per task: a file's code, its symbols, callers and callees, the matching
  doc passages, the equations its anchors name, and the existing knowledge to keep or update.
- Validate output: schema, line ranges, section partitions, depth rules, links that resolve.
- Freshness: sha256 of the described text; regenerate only what is stale.
- Import the knowledge files into the knowledge database.

## Skills (LLM, one per kind of knowledge)

1. Concept tree and flows (level 0 system, stages, sub-concepts by role, data flows).
2. Structural layers (from the dependency graph; upward arrows are layer breaks).
3. File and symbol explanations (plain language for a scientist who knows the physics).
4. Code regions: the abstraction ladder (function, sections, groups; standard forms below).
5. Cross-reference links (`[[name]]` markup resolved at build time).
6. Math links (equation labels to code lines and back).

Runner: `lantern generate --only stale`: context pack plus skill to the LLM, validate, retry on
failure. Claude Code by default (no API key); skills are plain text with a defined output format
so another LLM can be plugged in later.

## Rules learned from the owner so far (put these into the skills)

- Plain, direct language; no em dashes; CLAUDE.md naming of the project.
- No analogies. The `analogy` field is kept for compatibility but never shown; `lantern check` warns
  for a non-empty one.
- Concepts are named for roles and ideas and may cut across folders; flows name the data passed.
- Abstraction ladder: skip any level with a single child; at most three abstract levels inside a
  function (sections, groups, statements in standard form); sections partition the body with no
  gaps; groups only in sections over about 8 lines; function groups only in files with more than
  about 12 functions; flag functions over 250 lines.
- Single-line notes come from standard forms of C++ statements; written line notes only where a
  template misses the meaning (formulas, tolerances, index arithmetic, sign conventions, MPI).
- Commentary is an overlay and never mixed into the code; three labelled styles: standard form,
  from the index, Lantern note.
- Everything that names something is a cross-reference link.

## Later: a live assistant while browsing (owner idea, 2026-12-03, not designed yet)

- Ask questions about what is on screen; the context pack for the current view (concept, file,
  function, region, equations) goes with the question, so answers cite the code and link back.
- Generate quick tests on the fly for the file or function being viewed, run them, show results.
- UI: probably a floating panel over the canvas, like the sheet; undecided.
- Constraints to remember: the HTML file is static and must not hold an API key, so the live part
  needs a small local helper (`lantern assist`, bound to localhost) that the page talks to when it
  is running, and that calls the API or Claude Code headless. Generated tests run in a scratch
  directory, never in the repo, and are shown before they run.
- Testing C++ from Python needs a way in: through the command-line apps and run files (works
  today), the Python tools, or later Python bindings (nanobind or pybind11) for selected functions;
  a generated Catch2 snippet compiled against the build is the other route.

- Likely needs more than one static HTML page (several windows, a live helper). Path, cheapest
  first: pop-out windows of the same page kept in sync (BroadcastChannel); the local helper
  serving the page; a desktop shell (Tauri) only if those fall short. Keep the knowledge database
  and the renderer independent of the shell so this stays a swap, not a rewrite.

## Interaction log as the assistant's context (owner, 2026-12-03)

The page records semantic interaction events (views, zoom levels, viewport contents, clicks,
dwell hovers, searches, sheet state) with stable target ids that resolve in the knowledge
database. Given the log plus the knowledge database, any external LLM agent can reconstruct what
the user is looking at and working on (recent targets weighted by dwell, the current viewport,
failed searches) and offer live support without the user restating context. Live use needs the
local helper endpoint; the exported JSONL serves offline analysis. The log stays local.

### Context builder (to build with the helper)

The log can grow without limit (Reset log clears it); the context handed to an agent must be
small and still precise. A script turns the log plus the knowledge database into a context of a
fixed token budget:

1. Current state: view, level of detail, centered target, visible targets, open sheet and its
   line range, selection, any pinned cards.
2. Attention scores per target: time centered, dwell hovers, clicks and sheet time, each decayed
   by recency (a half-life of minutes), rolled up the hierarchy (region > function > file >
   concept) so scattered looks inside one function add up.
3. Recent trail: the last steps with repeats merged ("slepc_eps.cpp > MumpsRetry::set_up,
   4 min, back and forth with refine.cpp").
4. Signals: failed searches, loops between the same views, long dwell on one explanation,
   explanations opened and closed quickly.
5. Expansion within the budget: the top targets get the most detail (code lines on screen,
   their regions, the equation), the next ones a summary line, the rest only their names; stop
   when the budget is spent. Every item keeps its stable id so the agent can ask for more.

## Tests (owner question, 2026-12-03; plan, not built)

Most of it can be deterministic; an LLM is only needed to choose meaningful properties where no
template applies. A test needs an oracle, and the deterministic oracles are: regression (frozen
outputs, valid because floating point is pinned), invariants by function family, and the math
notes' sympy references.

1. Coverage map first: build with llvm-cov, run each Catch2 test case on its own, store per
   function and per line which test cases cover it. Lantern shows "tested by" links and a coverage
   overlay on the code (same overlay layer as the commentary). Cheap and immediately useful.
2. Characterization tests: harvest real arguments from call sites in tests and apps (the index has
   them), generate a Catch2 test from a template that calls the function with them and freezes the
   outputs. Compiled against the library, tagged [auto], run with cs_tests "[auto]".
3. Family templates, declared once and matched by concept, layer or [IM] label: operators exact on
   polynomials up to the degree they claim; maps round trip; derivative expansions against
   monomial algebra; solvers' backward error below tolerance; parity splits reproduce the full
   spectrum; base flows satisfy their ODE residual. Inputs come from type-driven generators
   (rapidcheck in C++, Hypothesis in Python) seeded for reproducibility.
4. Equation tests: an [IM] label with a sympy check gives a reference expression; evaluate it at
   random points and compare with the code's operator (as the second review did by hand).
5. In the viewer: a "Test this" action on a function shows its covering tests, its uncovered
   lines, and a generated test to run through the local helper (scratch directory, shown first).
   Python access to single C++ functions needs bindings (nanobind) for a chosen API; the Catch2
   route works without them.

### Micro tests: "try this function" (owner clarification)

The owner means quick probes of one function, not regression suites. Deterministic recipe:
- From the index: the signature (parameter and return types), its header, and real call sites.
- Arguments: copied from a real call site when one exists (e.g. a test's `Mapping::malik(4, 60)`),
  otherwise from a per-project recipe table that says how to build each type once (double -> 0.5,
  cplx -> 0.3+0.1i, Eigen vector -> seeded random of size n, Mapping -> identity or malik(4, 60),
  Problem -> cases::channel_os(40, 5000), PETSc-needing calls -> wrapped in the PETSc init guard).
- A template writes a tiny .cpp: includes, builds the arguments, calls the function, prints the
  result (and time), with optional checks (finite, no throw, a family invariant). It compiles
  against the built library in a scratch directory and runs; the snippet is shown and editable.
- Faster later: clang-repl (in Homebrew LLVM) with the library loaded as a shared object gives a
  C++ prompt per function with no compile cycle; Python bindings (nanobind) for a chosen API give
  the same in Python.
- In the viewer: "Try it" on a function opens the generated snippet in the sheet; run through the
  local helper; the output is logged as an event so the assistant sees it too.

## Math hook: LaTeX and SymPy (owner, 2026-12-03; plan)

vesuvius already has the pieces: docs/math/*.tex with labels, docs/math/sympy/*.py whose checks
name the [IM label]s they cover, and run_all.py. To hook them in:
1. Results per label: each check records (label, pass/fail, what was checked, residual, time,
   sha256 of the .tex equation, the sympy script and the tagged code lines) in a JSON file
   written by run_all.py. Lantern imports it into the knowledge database.
2. Status badge on every equation in the viewer: checked by SymPy, numerically checked against
   the code, not checked, failed, or stale (the equation, script or code changed since the run).
   A coverage list of unchecked labels ranks what to check next.
3. Notes against check: parse the equation as written in the .tex (sympy's LaTeX parser with the
   lark backend, macros from macros.tex expanded first) and compare it with the expression the
   script derives, so a transcription error between notes and check is caught. Only where the
   notation parses; elsewhere the script states the expression by hand, as now.
4. Code against math: lambdify the checked expression and compare with the code's operator at
   seeded random points (the equation tests in the Tests section).
   Tried 2026-12-03 with sympy 1.14 and lark 1.3.1: `-i \omega + i k_x U` parses but i is a
   plain symbol; `\frac{1-\beta}{Wi}` reads Wi as W*i; `\frac{d^2}{dy^2} u` fails (no
   derivative operators). So a preprocessing map built from macros.tex comes first: \Wi, \Rey and
   similar to single symbols, \ii to the imaginary unit, \D and d^k/dy^k to sympy derivatives.
5. Derivation steps: a multi-step derivation in the notes gets step labels; each step is one
   sympy assertion (the difference of consecutive forms simplifies to zero), so a failure points
   at the step.
6. In the viewer: "Check this" on an equation opens its script in the sheet and runs it through
   the local helper; the live assistant may draft a new sympy check, but only sympy's result is
   trusted, never the LLM's algebra.

## Later: review notes and flags (owner, 2026-12-03; not designed yet, needs care)

Purpose: review a codebase over several sittings and keep track of what you have reviewed, what you have not, and where you have questions.

- What a reviewer adds: free-text notes and flags or tags (reviewed, question, suspect, follow up, and user-defined) on any item that has an id: concept, layer, file, symbol, region, single line, equation, glossary term, arrow.
- Where it lives: in the page by default (browser storage, the same as the interaction log), so it survives closing and reopening the page with no server.
- The database has room for it from the start: review tables (reviewer, item id, kind, text, tags, created, updated, the commit and content hash the item had when the note was written). Exporting the database can optionally include them ("with my review notes"), and an exported database can be loaded back into a page.
- Care needed before building: identity of reviewers; merging notes from several reviewers or sittings; notes on items that moved or changed between commits (reuse reanchor and the hashes; flag notes whose item changed since); privacy (notes never leave the browser unless exported); notes are never mixed into the generated knowledge, and they are always shown as the reader's own.
- Uses that follow: review progress per stage and file ("41 of 113 files reviewed"), a list of open questions, filters in the outline, and context for the live assistant.

## Later: records of verification runs (owner, 2026-12-03; not designed yet)

Purpose: when you look at a part of the code, see which verification runs exercise it and what each run shows.

- Optional database tables: verification runs (name, kind: unit test, benchmark against a paper, convergence study, sympy derivation check, MPI or sanitizer run; command; commit; date; machine and build flags; result; numbers against the reference with tolerances; log location), and links from each run to the items it covers (tests to functions from the call graph and coverage; benchmarks to the physics and solver paths they use; sympy scripts to the equation labels they check).
- On the page: a "Verified by" section for each item, with what each run signifies in plain words ("reproduces Orr-Sommerfeld omega to 1e-10 against Orszag 1971 at Re 10000"), its date and commit, and a warning when the code changed after the last run.
- Sources for vesuvius: Catch2 tags and results, check.sh logs, the README validation table, docs/math/sympy/run_all.py output, refs/README.md for the papers.
- Hook now: none beyond keeping item ids stable; the tables are added when this is designed.

## Later: the project's official documentation (owner, 2026-12-03; not designed yet)

A section of the page for the project's own documentation (for vesuvius: README, docs/skeleton, docs/math with its PDF, user guides; for Sofia Flow: its manual and decision records), rendered readably, searchable with the rest, and cross-linked both ways: mentions of code, concepts and equations in the documents become links, and each item's lookup shows the documentation passages about it. Stored in the knowledge database like everything else (documents as sources, passages as items). Hook now: none beyond the mentions table and stable item ids.

## Later: project statistics (owner, 2026-12-03; not built)

Numbers about the codebase, from the index and knowledge databases (computed in build-db, stored as a statistics table, so the page only reads them):
- size: files and lines per language, folder, layer and concept (code, comment and blank lines separately); largest files and functions;
- symbols: functions, methods, classes, templates, macros; defined vs declared; inline, constexpr or template (header-only) vs out-of-line (non-inlined) functions; public vs internal;
- relationships: calls, includes, uses; fan-in and fan-out per function and file (most called, most calling); call depth from each entry point; strongly connected components; layer breaks;
- tests: test cases, assertions where countable, functions reached by at least one test (static, from the call graph);
- knowledge: coverage (files, symbols and lines with notes), verified vs unverified notes, stale items, equation tags and labels cited;
- trends between two indexed commits (growth, churn) when both are in the index.
Where: a Statistics page (reachable from the overview and the Index tab), plus small figures in context: counts in the right pane of each concept, layer, folder and file, and a one-line summary on the overview. Charts follow the page's palette.

## Testing the knowledge-agent instructions (owner, 2026-12-03; plan)

Order of work: finish the page; build what section 1 of docs/knowledge-agent-instructions.md lists as
missing (`lantern prepare` and `lantern packs`, the `checks/`, the `lantern check` additions, the
citation syntax, diagnostics, `provenance.verified`, Python statements, `lantern page-text`, the
screenshot command); then run the instructions end to end on small public repositories before Sofia Flow.

Candidates measured 2026-12-03 (shallow clones; raw lines with comments):
- LevelDB (google/leveldb): about 17,000 library lines and 8,500 test lines, C++, CMake, no outside
  dependencies; doc/impl.md, table_format.md and log_format.md give a reference structure. First.
- Ceres Solver: about 68,000 library and 44,000 test lines, numerical and template-heavy; needs Eigen
  (and possibly glog or abseil) to configure. Second: the closest to vesuvius and Sofia Flow.
- Later: Box2D (49,000 lines, now C, tests C support); pbrt-v4 (about 300,000 lines in src/pbrt, a scale
  test with a textbook as reference); Bullet (240,000 lines in src/), probably skipped.

Scoring, done by us (not by the agent, which runs without a person): hand-label the groups of each test
repository before the run; score the agent's concept tree against them with MoJoFM (Wen and Tzerpos,
IWPC 2004), a2a (Le et al., MSR 2015) and the adjusted Rand index together (each alone is weak), and
against the folder and cluster baselines; then drop one input at a time (documents, folders, run order)
and see how the scores move (the ablation of SARIF, ESEC/FSE 2023). Also run with and without the goldfish
checks and compare the newcomer scores of step 15. References are in docs/knowledge-agent-instructions.md
section 13 and docs/research.md.

## The page (lantern build)

One self-contained HTML file, built from the knowledge database alone. Rules it follows:

### Math typesetting

- All math is set by TeX at 10 pt and sized on the page in em of the text around it (10 pt of TeX
  is 1.05 em), so inline math matches the sentence it sits in and display math matches its pane,
  wherever it appears: descriptions, the right pane, hovers, margin notes, the lookup pane and the
  canvas. Inline math sits on the text's baseline.
- A display equation wider than its container breaks where the markup allows. The rule is generic
  (nothing in it knows a project, a file or a label). The build cuts each one-line equation, each
  line of a gathered block and each row of an aligned block (without its alignment marks) at its
  top level only: never inside braces (so never inside a fraction, a sub- or superscript or a
  \text), brackets, \left...\right pairs, absolute values or environments such as cases and
  matrices. Breaks come in four kinds: between equations (a \quad or \qquad, or a comma or
  semicolon with a relation in the whole clause on each side), before a relation, before a binary
  plus or minus (a sign before a number, as in n-1, stays put, and so does the relation after a
  short left side such as i), and after any other comma or at a quad after a label ending in a
  colon (lambda = 0:), which keeps the label with its equation. A line that does not fit breaks between its
  equations first: each equation then starts a line of its own, flush left, and stays whole when it
  fits. Only an equation that alone is too wide breaks inside it: before its relations (its left
  side starts the line, so a left side never ends a line with its relation on the next), then
  inside a part between relations that alone is too wide (at its signs), then inside a part
  between signs that alone is too wide (at its commas). Continuation lines are indented.
- A block (aligned, gathered, cases) is shown whole while it fits at 85 percent of the surrounding
  size or more, so its alignment stays; only below that does it break line by line as above.
- An equation that still does not fit (one unbreakable piece wider than the pane, or a table)
  shrinks, to no less than 85 percent of the surrounding size; then its continuation lines lose
  their indent; past that it scrolls sideways inside the equation only; the page never scrolls
  sideways.
- The code that applies these rules carries the same list in a comment (viewer.js, before eqImg;
  build.py, split_pieces).

## Lessons from the vesuvius run (moved from the knowledge-agent instructions, draft 8)

- Concepts first written as the folder tree renamed; they became a real abstraction only with
  inputs, program and outputs at the top and role names. Hence signals A and B and the tests.
- Wording first "what you give it", analogies and cute titles; replaced by plain technical terms.
- The first pass left 21 files unplaced and 15,750 lines uncovered. Hence coverage targets.
- Generated notes repeated the code; comments had regions of their own. Hence the region rules.
- Sample-checked notes: a full verification pass then rewrote 35 percent. Hence verify every note.
- Same-named functions overwrote each other's notes until keys used `name@path`; tests showed
  generated function names until the index read the test-case string.
- When the code moved (tags inserted), 1,843 regions were re-attached by reanchor, not rewritten.
- A cross-check of the notes' symbol tables found 36 names filed under the wrong file.

### Exports

`lantern build` can embed up to three exports, offered by an Export menu in the page header. An
export not built in is not offered; with none the menu is absent. Each is one zip with a manifest
(the commit if any, the date, and every file with its SHA-256):

- `--snapshot`: "Export files", the source files at the described commit (`git ls-tree` of that
  commit; the working tree when the repository has no git), under `files/`.
- `--snapshot-git`: "Export with history", a git bundle of the commit and its history; `git clone
  <project>.bundle` checks it out. Made in a temporary bare repository that fetches from the source
  one, so nothing is written there.
- `--embed-db`: "Export knowledge database", the database the page was built from, byte for byte.

The files and history come from `--repo` (default: the root recorded in the database); the page
data itself still reads only the database. `--snapshot-max-mb N` (default 50) caps the exports
together; over it the build stops and names the sizes. `lantern extract <page.html> <outdir>` writes
every export out and checks each file against its manifest. The build is deterministic: zip entries
are sorted and stamped with the commit date, and git packs with one thread, so the same database
and commit give a byte-identical page.

## What must exist now (hooks), so all of the above stays an extension, not a rewrite

Owner decision (2026-12-03): do not build the items above yet; make sure the structure allows them.
1. Stable ids for every target (symbol key, file path, folder, concept, layer, region, statement,
   IM label, test case), used everywhere: knowledge files, both databases, the HTML, the log.
   Exists: `top`, `concept:`, `flow:`, `layer:`, `folder:`, `file:`, `symbol:<name>@<path>`,
   `region:<path>:<a>-<b>`, `eq:` in the knowledge database (provenance, links, facts, search) and
   the page log. Statements and test cases have no id yet.
2. A generic facts table in the knowledge database: (target id, kind, payload JSON, source,
   produced at, sha256 of inputs). SymPy results, coverage, micro test outputs, review findings
   and future kinds go here without schema changes. Exists (`facts`); filled today from the
   knowledge files and the index plugin.
3. A per-project plugin (module_of, facts, and later recipes for micro tests and the LaTeX macro
   map). module_of and facts exist; the recipes do not.
4. In the page: a registry for sheet tabs, for actions on a target ("Try it", "Check this",
   "Test this" shown disabled until the helper exists) and for badges computed from facts. Exists.
5. The interaction log with stable ids and the LANTERN_LOG_ENDPOINT hook. Exists.
6. The renderer reads only the knowledge database and is independent of the window shell. Exists:
   `lantern build --db <name>.lantern.sqlite` reads nothing else (no knowledge files, math
   directory or working copy); `build-db` stores the non-indexed members' text and the math.

Also built (2026-12-03):
- Knowledge files in the project repo: vesuvius `docs/lantern/` (project.json, concepts.json,
  layers.json, files/<source path>.json, lantern.toml), split from the old single content.json
  by `tools/split_content.py` with a reverse check.
- Provenance on every item (model, prompt and version, date, input hashes, reviewed); the 2026-12-03
  vesuvius items are backfilled as generated by claude-sonnet-5-5 (layers: claude-opus-5-5), not
  reviewed.
- The knowledge database: index tables plus concepts, flows, layers, notes, regions, links, math
  labels and `[IM]` tags, provenance, facts, FTS5 search, and the views stale_items,
  unreviewed_items, functions_without_regions, unresolved_links (README, "Knowledge database").
- `lantern check` (the old check_content.py, generic, now also checking file and symbol hashes and
  provenance) and `lantern reanchor` (below, readiness item 9).
- One hash rule for build-db, build, check and reanchor. The 1843 stale regions of 2174 reported
  after the `[IM]` tags were all line shifts: at the old commit 2174 of 2174 matched with both the
  validator's and the build's method. The index's own `code_hash` (exact extent by columns)
  differs from the line hash the notes use for 149 of 439 symbol notes; both are accepted.

## Sofia Flow readiness (near term; checked 2026-12-03)

Sofia Flow at 13b5968d: about 134k lines of C++ (317 .cpp, 202 .hpp), 79k lines of Python (mostly
verification/ and docs/), 14k lines of LaTeX in several documents, 635 Markdown files (152
decisions, reviews, dossiers, packets, LOG, SPEC, PLAN), several build trees with
compile_commands.json. Roughly ten times vesuvius, two languages, and a large written record.
What that needs, in priority order:

1. Output that scales: one HTML file will not (vesuvius is already 14 MB). Write a folder: a small
   index.html plus per-file and per-view data chunks loaded on demand with script tags (works from
   file://, no server). Graphviz layouts cached by hash so rebuilds only redo changed views.
2. Python as a first-class language: index it with the stdlib ast module (functions, classes,
   calls, imports; deterministic), same tables and ids as C++. Links across languages where they
   exist (scripts that generate or check C++, tools called from tests). Built: the ast indexer,
   enabled per language in lantern.toml (`[index.python] paths`); vesuvius indexes tools/*.py,
   tests/reference/*.py and docs/math/sympy/*.py (25 files, 95 definitions). Cross-language links
   are not built.
3. The written record as targets: decisions, reviews, dossiers, packets and LOG entries get ids;
   references in code and docs ("decision 0013", review ids) are extracted by pattern and become
   links both ways. Review findings become facts on the code they name.
4. Several math documents: implemented_math plus lec_note, solver_implementation and others;
   labels namespaced by document; the tag checker already exists in Sofia Flow (check_tags.py).
5. Partitions and independence: the plugin declares partitions (for example the verification
   oracle and the solver) and rules such as "context for one never includes the other's numbers";
   the generator and the live assistant respect them. Projects never share a database (the
   vesuvius rule: no vesuvius eigenvalues to Sofia Flow until its oracle has committed its own).
6. Provenance and review state on every knowledge item: generated by (model, skill version, input
   hashes), date, and reviewed by a person or not. Audit views can show only reviewed items.
   Built in the files and the database (view unreviewed_items); the page does not show it yet.
7. Incremental everything: index per translation unit by hash, generation only for stale items,
   batched and run in parallel, with a cost estimate before a run; cheaper models for leaf items
   (symbols, regions), stronger ones for concepts and layers.
8. Build configurations: index the configuration that matters (the plugin names the build tree)
   and record which one; code under other #if branches is marked as not indexed.
9. Re-attaching knowledge after refactors: when a symbol key disappears, match by name plus code
   hash or by moved text before declaring the note orphaned. Built for moved lines: `lantern
   reanchor` (regions by old text from git, exact then with added comment lines; file and symbol
   note hashes when only comments were added). On vesuvius after the [IM] tags: 1843 regions moved
   (1570 exact, 273 with comment lines), 57 file and 75 symbol notes refreshed, none failed.
   Renamed or deleted symbols are not handled yet.
10. A non-blocking "lantern stale" report the project's check script can print.

## Appendix: the prompts used for vesuvius (first drafts of the skills)

These were run as one-off agents on 2026-12-03. Paths refer to that session's scratch folders.

### Content: concepts, files, symbols

```text
Write the plain-language content layer of Lantern (a code explorer) for the vesuvius codebase. Read /Users/ismail/Developer/vesuvius/README.md, the skeleton docs in /private/tmp/claude-501/s/662711548226/scratchpad/skeleton/docs/skeleton/*.md, and the code at /Users/ismail/Developer/vesuvius (read only; do not modify it). The index is /Users/ismail/Developer/lantern/vesuvius.sqlite (SQLite; tables files, symbols, occurrences, relationships; read with python3 sqlite3) and lists the indexed files and symbols.
Shared content file (the contract between the two agents): /Users/ismail/Developer/lantern/examples/vesuvius/content.json
{
  "project": {"title": "vesuvius", "plain": "<3-6 sentence plain-language summary: what it computes, for whom, inputs, outputs>"},
  "concepts": [   // a tree; these are the conceptual layers above modules and files
    {"id": "solve", "title": "Find the eigenvalues", "plain": "<2-5 plain sentences: what this part does and why, no jargon without a gloss>",
     "parent": null,               // null = top layer (the pipeline stages); else the id of the parent concept
     "order": 3,                   // left-to-right / top-to-bottom order among siblings
     "members": ["src/solvers/slepc_eps.cpp", "include/cs/solvers/slepc.hpp"],   // files that belong here (leaf concepts); every indexed file must belong to exactly one leaf concept
     "math": ["solvers.slepc_eps:shift_invert"]   // optional [IM] labels most central to this concept
    }],
  "flows": [ {"from": "<concept id>", "to": "<concept id>", "label": "<what passes, plain words, e.g. 'sparse matrices A and B'>"} ],  // between siblings (same parent), and from helper tools to what they feed (e.g. tools/gen_compressible.py generates the compressible rows)
  "files":   {"src/problem.cpp": {"plain": "<3-6 plain sentences>", "sha256": "<of the file text it describes>"}},
  "symbols": {"cs::Problem::assemble": {"file": "src/problem.cpp", "plain": "<1-3 plain sentences>", "math": ["core.problem:assemble"], "sha256": "<sha256 of the symbol's source lines>"}}
}
Math: the companion notes are in /private/tmp/claude-501/s/662711548226/scratchpad/notes/docs/math (LaTeX; labels like core.problem:assemble; anchors.tsv maps label -> symbol -> file; implemented_math.pdf is built there).
Your job: produce content.json.
- Concepts: 5 to 8 top-layer pipeline stages a newcomer understands (for example: Read the run settings; Describe the physics; Turn equations into matrices; Find the eigenvalues; Follow and analyse the results; Write the outputs; Helper tools; Tests), each with 2 to 6 sub-concepts, and every indexed file in exactly one leaf. Flows between siblings with plain labels; the tools/ scripts must connect to what they feed (generated code, converted inputs, checks), not float alone.
- Plain-language explanations for every concept, every indexed file, and every public function/class in include/cs and every app main (several hundred symbols; skip trivial getters). Audience: a scientist who knows the physics but not this code. Say what it does, why it exists, and what it hands on; gloss jargon (MUMPS, shift-invert, ultraspherical) in a few words. 1-3 sentences per symbol, 3-6 per file. Accurate: read the code, do not guess.
- Math links: attach [IM] labels from /private/tmp/claude-501/s/662711548226/scratchpad/notes/docs/math/anchors.tsv to symbols and concepts.
- sha256 of the described text so stale explanations can be flagged later.
Write a small validator script examples/vesuvius/check_content.py (stdlib) that checks: every indexed file in exactly one leaf concept, every flow endpoint exists, every math label exists in anchors.tsv, every symbol name exists in the index. Run it until clean. Plain direct language, no em dashes. Commit in /Users/ismail/Developer/lantern (branch main) with a message ending "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>". Report in under 150 words.

Follow-up sent to the same agent:
The owner stresses: "you need to add conceptual layers to lantern that abstracts the codebase." Make sure content.json is a real abstraction, not the directory tree renamed:
- Add a level 0 "What it does" above the stages: inputs (run file, papers' parameters) > vesuvius > outputs (eigenvalues, curves, CSV/HDF5), as concepts with flows (parent null, then stages under a single root concept id "system").
- Stages and sub-concepts are named for roles and ideas (e.g. "Build the eigenvalue problem", "Shift and invert to find modes near a target"), and they may cut across directories; one directory can feed several concepts.
- Each concept's "plain" says what idea it embodies, its inputs and outputs, and how it fits the level above. Add an optional "analogy" field (one sentence) where it helps. (Superseded: no analogies; see the owner's rules above.)
- Flows carry data names in plain words.
Keep the schema otherwise unchanged; the viewer agent builds on it.
```

### Code regions

```text
Write code-region commentary for Lantern's overlay layer on the vesuvius source (read only: /Users/ismail/Developer/vesuvius at master; the index /Users/ismail/Developer/lantern/vesuvius.sqlite has symbol extents; existing plain texts are in /Users/ismail/Developer/lantern/examples/vesuvius/content.json). Add a top-level key to content.json (do not change other keys; another agent edits the viewer, not this file):
"regions": {"src/problem.cpp": [{"lines": [285, 335], "kind": "function|section|math|check|loop", "title": "<short plain title>", "plain": "<1-3 plain sentences>", "math": ["core.problem:assemble"], "parent": <index of the enclosing region in this list or null>, "sha256": "<of those lines>"}]}
For every function longer than about 15 lines in src/ and apps/ (C++), mark its logical sections (setup, assemble, solve, check convergence, retry, write output, ...) as nested regions under a "function" region, plus "math" regions for lines carrying [IM label] comments if present, and "check" regions for error and convergence checks. Titles 2-6 words, plain text 1-3 sentences for a scientist who knows the physics but not this code: what the lines do and why. Accurate: read the code. Line numbers must match the current files exactly; sha256 of the exact lines (joined with \n, as in the file). Extend examples/vesuvius/check_content.py to check regions (lines in range, nesting consistent, hashes match, math labels exist in /private/tmp/claude-501/s/662711548226/scratchpad/notes/docs/math/anchors.tsv) and run it clean. Plain language, no em dashes. Commit on lantern main (only content.json and check_content.py), message ending "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>". Report under 100 words: functions covered, regions written.
```

Follow-ups sent to the same agent: line regions only where a template misses the meaning; regions
are abstraction layers that partition each function; the depth rules above; `[[name]]`
cross-references resolved by check_content.py.

#### Rules for region notes (notes-quality-2026-12-03)

These hold for written and generated regions alike; `lantern fill-regions` follows rules 2 to 4 itself,
so they survive regeneration (tests: `test_fill_rules`).

1. Every line stays covered, but a region's note must say something the line does not. It never
   repeats the code text and never repeats the title. A note that only restates "Includes: <x>",
   "Macro #define ...", "Comment: ..." or "Opens namespace n" is a defect.
2. Comment blocks are not regions of their own. Each is attached to the code region it describes by
   extending that region: normally the next one; a comment directly under a region and followed by a
   blank line goes to the previous one. A written region is extended the same way, and so are its
   first or last partition children, so the partition still tiles it.
3. The file preamble (leading includes, defines, using-declarations, forward declarations, and the
   comments among them) is one region titled "Preamble", top-level, with a written note: what it
   pulls in and why, in plain precise terms (for example "Uses the LAPACK C interface, with
   std::complex as LAPACK's complex type so the C++ code can pass std::complex arrays directly; the
   rest is the standard library."). Python files get the same for their imports.
4. Namespace openers join the first region inside, namespace closers and lone closing braces join the
   region before; blank lines never form regions of their own.
5. A region still left to `fill-regions` (a function without a note, a declaration group, a test case
   in a header) gets a real note, 1 to 2 sentences, for a scientist who knows the physics but not the
   code, from the symbol note, the code and the math notes. Kind `auto` stays only on regions whose
   note is generated (a copy of the symbol note, or the fallback built by `fill-regions`); a written
   note gets kind `group` at top level (checks accept it there) and provenance with the model and the
   skill that wrote it. Notes use plain words, no em dashes, no [[references]] to nothing.

### Structural layers

```text
Add a second conceptual view to Lantern (/Users/ismail/Developer/lantern, branch main; read README.md and the build command first): the STRUCTURE in conceptual layers, next to the existing pipeline view (concepts/flows in examples/vesuvius/content.json). The owner asked for "conceptual layers in the structure".

1. Format: add to content.json a "layers" list, generic for any project:
   "layers": [{"id": "apps", "title": "Programs you run", "plain": "<2-4 plain sentences: what this layer is responsible for and what it may rely on>", "order": 0, "members": ["apps/cs_eig.cpp", ...]}, ...]
   order 0 is the top (closest to the user); a layer may use the layers below it. Every indexed file belongs to exactly one layer. Document it in the README beside the concept tree, and extend examples/vesuvius/check_content.py to validate it.
2. vesuvius layers: derive them from the actual include and call dependencies in vesuvius.sqlite (relationships table), not from folder names. Likely: programs you run (apps) > study tools (sweeps, neutral curves, tracking, Briggs, critical points) > eigenvalue solvers (dense, SLEPc, refine) > problem assembly (Problem, PolyOperator, parity, energy norms) > physics models and base flows > numerical foundation (Chebyshev, ultraspherical operators, mappings, args/io) > external libraries (PETSc/SLEPc/MUMPS, LAPACK, Kokkos, MPI, Eigen, HDF5, shown as one box from the include list). Adjust to what the dependencies say; tests and tools sit in a side column. Plain titles and explanations, an "analogy" line where it helps (superseded: no analogies).
3. Viewer: a toggle at the top, "How it works" (pipeline, existing) and "How it is built" (layers). Layers draw as horizontal bands, top to bottom (Graphviz rank=same per layer, or clusters stacked), with aggregated dependency arrows between layers and, when a layer is opened, between its files. Arrows that go upward (a lower layer using a higher one) are drawn in red and listed in the side panel as "layer breaks"; this is part of the audit. Clicking a file goes to the same file view as the pipeline view, and the breadcrumb and outline show which view you are in. A file's side panel shows both its stage and its layer.
4. While there: assign the three unplaced test files to concepts, and refresh the explanations flagged "may be out of date" (reread the current code at /Users/ismail/Developer/vesuvius, read only; update text and sha256).
5. Rebuild vesuvius.html with the same command as before, run the validator, the unit tests and the headless view walk you used before. Plain direct language, no em dashes. Commit on main, messages ending "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>". Report in under 150 words: the layers you chose, any layer breaks found, and what to open first.
```
