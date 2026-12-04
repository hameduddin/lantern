# Building a project's knowledge database: instructions for the knowledge agent

Draft 3, 2026-12-03 (checked against how the vesuvius knowledge was actually built; section 10 lists what that run taught). Written with Sofia Flow as the first user after vesuvius, but generic: the
agent applies them to the project it works in, filling in the project facts of section 1 from the
project's own documents. Read all of this before starting, then Lantern's README.md (file formats,
commands) and docs/knowledge-pipeline.md (pipeline and the rules learned so far).

## 1. Before starting: the project facts

Find these in the project's own instructions and documents, and write them at the top of your
report. Every later step refers to them.

- The commit you describe, and why that one (for a project in active development: its latest
  reviewed or accepted state, not a work in progress).
- The project's rules for agents: branches, records, logs, locks, review processes, files other
  sessions own. Your work must not touch any of them (section 2).
- The authoritative documents, in order of authority (specification, plan, mathematical notes,
  design or skeleton documents, conventions), and the code's citation conventions (equation tags,
  requirement ids, decision ids).
- Independence rules: any agent or partition that must not see certain material (for example an
  oracle that writes expected values without reading the implementation), and any rule about
  material from other projects.
- Naming and notation rules (symbols, variable names, words to avoid), and the project's glossary.
- The build configuration that matters, and where its compile commands are.
- The languages, and which files of each are code worth indexing.

## 2. Isolation

- Work in your own clone, on your own branch, started at the commit of section 1. Commit only
  there. Never commit to, merge, push or rebase the project's other branches; never write into
  other sessions' clones or build directories.
- Write nothing into the project's records (logs, decision records, review files, plans, task
  files) and take no ids from their sequences. Run none of the project's tools that change state,
  take locks or start long builds. Read-only tools are fine.
- Do not configure or build the project. Index with an existing compile commands file (a copy);
  if it is stale for your commit, say so in the report.
- Knowledge files live in `docs/lantern/` on your branch until the owner decides where they go.
- **Independence.** Knowledge notes describe the implementation, so the knowledge files, the
  databases and the page are implementation material. If the project has an agent or partition
  that must not see the implementation, none of this may be placed where it reads, and notes on
  that partition's own files describe what they check, against what, and why, without restating
  its expected values or tolerances as numbers. Use nothing from another project as input
  (its knowledge, databases, pages or results); other projects' files are format examples only.

## 3. Sources and authority

Read, in the order of section 1: the specification and plan, the mathematical notes (always the
LaTeX source, never text extracted from a PDF), design and skeleton documents, the code with its
header comments and tags, the tests and verification material, the tools. The project's written
record (decisions, reviews, reports, logs) explains why code is as it is: cite it by id where it
explains a choice; do not restate it.

When documents, comments and code disagree, the note says what the code does, and the
disagreement goes into the report as a finding with file and line. Never resolve it silently.

## 4. Language

- The project's naming and notation rules, from its own documents.
- Plain, precise language for a reader who knows the science but not this code. Proper technical
  terms (input parameters, time step, eigenvalue, execution space); never baby talk; a term is
  explained once, in the glossary, not in every note.
- No em dashes. No quotes around names of parts of the code; write the name, or a `[[link]]`.
- A note says something the code does not: never repeat the code text, never repeat the title in
  the body, never pad.

## 5. Steps

Two checkpoints break the run (section 5a): the owner looks at the concepts and layers before any
notes are written, and a pilot of a few files goes through notes, regions and verification before
the work is scaled up.

In this order. Commit at the end of each step (messages end with the attribution line the project
uses) and run `lantern check` after each.

**0. Configure, index, estimate.** Write `docs/lantern/lantern.toml` (languages, the compile
commands copy, excludes for vendored code, build trees, generated files and data files, Python
paths, modules from the project's own block or component structure). Index. Report files,
symbols and relationships per language and every file that failed to parse. Estimate the cost of
steps 1 to 8 (items, model, tokens) before going on.

**1. Project, concepts, flows** (strongest model). The project in a few sentences: what it
computes, for whom, inputs, outputs. A concept tree named for roles and ideas, which may cut
across folders: one root for the program with inputs and outputs beside it, stages, then
sub-concepts. If the project has its own overview or skeleton diagrams, start from them so the
page and the project's documents tell the same story, and check them against the code. Every
indexed file in exactly one leaf concept; tests, verification and tools in their own concepts,
joined by flows to what they check or generate. Flows name the data that passes.

**2. Layers** (strongest model). From the project's stated dependency rules and any tool that
enforces them, checked against the index's relationships. List every layer break the index shows,
with files; never shape the layers to hide one. External libraries as an external layer; tests,
verification and tools as side layers. Respect the size budget: about 9 parts per level, grouped
into tiers when there are more.

**Checkpoint A (owner).** Stop after steps 1 and 2: send the owner the concept tree, the flows and
the layers (screenshots of the overview, one stage and the Architecture view, plus the list of
layer breaks). Notes written before the concepts are right are wasted; on vesuvius the concepts
were renamed twice after the owner looked.

**3. Folders.** Every folder with tracked files: title, one-sentence summary, a short description
(what lives there, relation to neighbouring folders, which concepts it serves, what a newcomer
must know, such as frozen or vendored files).

**Pilot (before step 4 at scale).** Take 3 to 5 files of different kinds (a numerical kernel, a
driver or program, a header of declarations, a test, a script) through steps 4, 5 and 8, build
the page, take screenshots, and judge them against section 4. Fix the instructions you give the
subagents (not just the notes) until the pilot is clean, then scale. Show the pilot to the owner
with Checkpoint A if it is ready.

**4. File and symbol notes** (parallel batches by component). Every indexed file, 3 to 6
sentences. Every public declaration, every program entry point, every script function used
outside its file, 1 to 3 sentences. Use header comments and the mathematical notes; link
equations by their labels, namespaced by document when there are several. Key symbols by qualified
name; when the same name is defined in several files (several programs' `main`, overloads in
different files, test helpers), key them `name@path` so one note never overwrites another. Test
cases are named by their test-case string and tags, not by the framework's generated function
names; check the index shows them so before writing test notes.

**5. Code regions** (parallel batches). The abstraction ladder of docs/knowledge-pipeline.md:
function, sections that partition the body, groups only in sections over about 8 lines,
standard-form single lines; no level with a single child; flag functions over 250 lines.
Numerical kernels: sections follow the operation order of the mathematical notes, each citing its
equation. Then `lantern fill-regions` so every line is covered, and a real note for each region
it could not fill from a symbol note (file preambles: what is pulled in and why). Run it a second
time: it must change nothing. Comments are never regions of their own; they extend the region
they describe.

**Cross-checks** (deterministic, after step 5). If the mathematical notes map symbols to code
names (tables of symbol, code name and type), check that every code name occurs in the file its
section names; report each miss as a finding (on vesuvius this found a table filed under the wrong
file). Check that every equation tag in the code resolves with the project's own tag tool (run
read-only). Findings go to the report; the project's documents are not yours to fix.

**6. Glossary.** From the project's glossary, parameter lists and the terms the notes use; one
sentence each, aliases, links to equations.

**7. Facts** (deterministic, a plugin on your branch). Whatever the project records in
machine-readable form: input parameters with type, units, default and range on the code that
reads them; equation tags per line from the project's own tag tools (run read-only); the work item
or record that created each file; frozen status. Facts only, no prose.

**8. Verification of every written note** (agents that did not write the notes). Check each claim
against the code: what is computed, inputs and outputs, conventions and signs, error behaviour,
libraries called, equation links. Classify correct, fixed, or not verifiable from the code
(rewrite to what the code shows); mark each note `verified: {by, skill, result}`; remove levels
that restate their parent. Every note, not a sample: on vesuvius this pass rewrote 35 percent.

**9. Build and look** (then a crawl). `lantern build-db`, `lantern build`, screenshots of the overview, two
stages, a group, a numerical kernel with its margin notes, a function, the Architecture view and
the Files view. Judge them; fix the knowledge where the page shows a knowledge problem; report page
problems without fixing the page. Then have a small-model agent crawl the page (every level, hover,
open, back, search) and list sloppy spots: wrong or empty notes, names that do not link, text
that repeats the code, missing descriptions. Fix the knowledge ones.

## 5a. Rules that apply throughout

- Coverage targets, all checked by `lantern check` at the end: every indexed file in one leaf
  concept, one layer and one folder; every file and every public symbol with a written note; every
  line in a region; no region whose note is only generated, except those copying a written symbol
  note. Nothing in "not placed yet".
- No analogies, no cute titles, no headings in the second person. Titles are what the part does,
  in the project's terms.
- If the project's code changes while you work (for example tags added to comments), do not
  regenerate: `lantern reanchor`, then regenerate only what reanchor could not place.
- Subagents follow the project's commit attribution rule, and their own model is named in the
  provenance, not in place of the project's rule.
- Every subagent report states what it did not check. Read its diff before you merge it.

## 6. Models and batches

- Strongest model: concepts, flows, layers, the final review.
- Mid model: folders, notes, regions, glossary, verification; parallel subagents of 10 to 20 files
  grouped by component, each given sections 2 to 4 and its file list, each writing only its files.
- Small model: mechanical extraction only (lists, tables, counts), never notes.
- Check a sample of every batch yourself before merging it.

## 7. Provenance and freshness

- Every item carries provenance as in Lantern's README (model, skill name and version, date,
  input hashes, reviewed null).
- `docs/lantern/project.json` records the commit described and the compile commands used.
- Updating: move the branch onto the project's next accepted commit (it holds only docs/lantern),
  `lantern reanchor`, `lantern check`, regenerate only stale items, verify those.

## 8. Report what Lantern lacks for this project (do not build it)

For example: output too large for one file, several mathematical documents, the written record
as link targets, partitions in the page and in any context builder, languages not indexed.

## 9. Report

Under 400 words, with tables in `docs/lantern/REPORT.md` on your branch: the project facts of
section 1; commit and compile commands; files and symbols indexed, parse failures; coverage (files,
symbols, lines in regions, written vs automatic regions); verification counts with examples of
fixes; findings (documents vs code, layer breaks, files without a clear concept), each with file
and line; page problems; cost per step; and what to change in these instructions.

## 10. What the vesuvius run taught (why the rules above exist)

- Concepts were first written as the folder tree renamed; the owner asked for a real abstraction
  with inputs, the program and outputs at level 0. Hence the checkpoint and the role names.
- Wording was first "bird-brained" (what you give it, cute titles, analogies); a rewording pass
  replaced it. Hence section 4 and the no-analogy rule.
- The first pass left 21 files unplaced, 51 long functions without regions and 15,750 lines
  uncovered; coverage was completed later by fill-regions and written notes. Hence explicit
  coverage targets from the start.
- Generated notes repeated the code ("Includes: <complex>") and comments had regions of their
  own. Hence the fill-regions rules and the no-repetition rule.
- Notes were written in parallel and sample-checked only; a full verification pass then rewrote
  390 of 1,112 (35 percent): wrong guards, wrong pole location, wrong coefficient counts. Hence
  verification of every note by agents that did not write it.
- Same-named functions in different files overwrote each other's notes until keys used
  `name@path`; Catch2 tests showed as generated function names until the index read the
  test-case string.
- The code changed under the knowledge (equation tags inserted): 1,843 regions moved and were
  re-attached by reanchor without regeneration.
- A cross-check of the notes' symbol tables found 36 code names not in their section's file, which
  led to a documentation fix in the project (made by the project's own process, not by the
  knowledge agent).
