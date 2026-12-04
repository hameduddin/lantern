# Building Sofia Flow's knowledge database: instructions for the knowledge agent

Draft 1, 2026-12-03. For Sofia Flow only; a general version comes after Sofia Flow works.
These instructions are written for a Claude Code session (Opus, medium effort) that builds the
Lantern knowledge files for Sofia Flow and from them its knowledge database and page. Read all of
this before starting. Read Lantern's README.md and docs/knowledge-pipeline.md next; they define
the file formats, the commands and the rules learned on vesuvius.

## 1. What you produce

1. Knowledge files for Sofia Flow (project, concepts and flows, layers, folders, glossary, one file
   per source file with its file note, symbol notes and code regions), in Lantern's format.
2. The index database (lantern index) and the knowledge database (lantern build-db) built from
   them, and the page (lantern build), checked by screenshots.
3. A report: coverage, what was verified and how, open questions, cost.

You write knowledge. You do not change Sofia Flow's code, documents, tests, records or tools, and
you do not change Lantern's page code (another session owns it; report what the page needs).

## 2. Isolation from the Sofia Flow sessions (read first)

Sofia Flow is built by several sessions under strict rules (its CLAUDE.md: coder on branch
`claude`, transport on `claude-p3`, owner on `owner` and `fixtures`, with researcher,
reviewer and oracle agents, LOG.md, packets, decision records and merge windows). Your work must
be invisible to them:

- Work in your own clone: `git clone ~/Developer/sofia-flow ~/Developer/sofia-flow-lantern`,
  then `git checkout -b lantern <commit>` where `<commit>` is the latest accepted packet
  commit on `claude` (a commit named `Pnn: accepted`); record it. Never commit to `claude`,
  `claude-p3`, `owner`, `fixtures` or `main`, never merge any of them into anything,
  never push, never write to the other sessions' clones (`~/Developer/sofia-flow*`).
- Knowledge files live in `docs/lantern/` of your clone, on branch `lantern` only, until the
  owner decides where they go.
- Never write to LOG.md, packets/, decisions/, reviews/, dossiers/, docs/sofia-flow-coordination
  notes, or use a decision number. Never run tools/accept.sh, precheck.py, records.py,
  merge_window.py or anything that takes a build lock. Never build in the other clones' build/
  directories.
- For the C++ index, use a copy of an existing `compile_commands.json` (mac-release is the
  default; record which). Do not configure or build Sofia Flow. If the compile commands are
  stale for your commit, report it rather than building.
- **Oracle independence.** Sofia Flow's oracle agent must never see implementation code (its
  agent file: "Do not read implementation code"). Your knowledge files describe the
  implementation, so they, the databases and the page are implementation material: they must
  never be placed where the oracle reads (packets/, verification/, docs/math/, docs/notes/,
  docs/skeleton/), and the report must say so. Notes on oracle files (`verification/`, tests
  committed with `Oracle-By: oracle`) describe what is checked, against what reference and
  why, and must not restate expected values or tolerances from them as numbers.
- **Project independence.** Use nothing from vesuvius as input: not its knowledge files, its
  databases, its page or its results (vesuvius rule: no vesuvius eigenvalues to Sofia Flow until
  its oracle has committed its own). Lantern's vesuvius files are format examples only; do not
  open vesuvius.lantern.sqlite or vesuvius.html.

## 3. Sources, in order of authority

1. `SPEC.md` (authoritative), `PLAN.md` (blocks, packets, needs).
2. The mathematics: [IM] `docs/math/implemented_math.tex` and `docs/math/sections/` (governs
   the code), [SI] `solver_implementation.tex`, [LN] `lec_note.tex`, [CD]
   `nat_interpolation.tex`, `docs/notes/*.tex`. Read the .tex, never text extracted from a PDF.
3. The skeleton: `docs/skeleton/` (F0 to F4 diagrams, blocks and folder tree, files, file
   skeletons, variables and types, functions, parameter list, header conventions, Kokkos/MPI and
   library rules, rule index). It was written as a map of the code before the code; use it as the
   starting point of the concept tree and check it against the code as it now is.
4. The code: `include/sofiaflow/`, `src/`, `apps`, `tests/`, `tools/`, `verification/`,
   `bench/`, `cases/`, `cmake/`. Its declarations carry the header-convention comment blocks
   and the equation tags (`// [SI eq:...]`, `[IM ...]`, `[SPEC dev:n]`).
5. The written record (decisions, reviews, dossiers, packets, LOG.md): read it to understand why
   code is as it is; cite it by id (decision 0013, packet P2j) in notes where it explains a
   choice. It is not knowledge to restate.

When the skeleton, a comment and the code disagree, the code decides what the note says, and the
disagreement is recorded as a finding (section 9), not silently resolved.

## 4. Naming and language

- Sofia Flow's own conventions and symbols from SPEC.md (its Glossary and notation) and [IM].
  Never import vesuvius's naming rules.
- Plain, precise language for a reader who knows the physics (turbulence, viscoelastic flow,
  DNS) but not this code. Name things with their proper terms (time step, spectral transform,
  conformation tensor, Kokkos execution space); never baby talk ("what you give it"); gloss a
  term once, in the glossary, not in every note.
- No em dashes. No quotes around names of blocks; write the name, or a `[[link]]`.
- A note says something the code does not: never repeat the code text, never repeat the title in
  the body.

## 5. Steps

Do them in this order; commit at the end of each step on branch `lantern` with a message ending
"Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>". Run `lantern check` after every step.

**Step 0. Set up and index.**
- Clone and branch as in section 2. Write `docs/lantern/lantern.toml`: languages cpp and python;
  the compile commands copy; excludes (third_party, build*, the generated PDFs' by-products,
  `*.h5`); Python paths (tools/, verification/, docs/math/mirror/, docs/math/sympy/, bench/);
  modules from the blocks of docs/skeleton/02 (one module per block).
- Index; report files, symbols and relationships per language, and every file the index could
  not parse.
- Estimate the cost of steps 1 to 8 (items per step, model, tokens) and write it in the report
  before going on.

**Step 1. Project, concepts and flows** (Opus).
- Project: what Sofia Flow computes, for whom, its inputs (cases, parameters) and outputs
  (fields, statistics, restarts).
- Concept tree: start from F0 (the six boxes), F1.1 (set up), F1.2 (time loop), F3 (one time step:
  slots S1 to S4) and F4 (the ten non-trivial functions), so the page and the skeleton tell the
  same story; one root concept for the program with inputs and outputs beside it. Names are roles
  and ideas, may cut across folders, and agree with the skeleton's names where those are good.
  Every indexed file in exactly one leaf concept; tests, verification and tools in their own
  concepts, connected by flows to what they check or generate.
- Flows name the data that passes (fields, buffers, spectra, statistics), from F3's buffers where
  they apply.

**Step 2. Layers** (Opus). Derive from SPEC's Dependency rules, docs/skeleton/12 (each external
library in its one block; dispatch only in `exec`) and what `tools/check_includes.py` and
`tools/rules.py` enforce, then check against the index's relationships. Every layer break the
index shows is listed in the report with the files involved; do not adjust layers to hide one.
External libraries (Kokkos, MPI, FFTW, HDF5, ...) as an external layer. Tests, verification and
tools as side layers.

**Step 3. Folders** (Sonnet). `folders.json`: every folder with tracked files, title, one-sentence
summary, a short description (what lives there, how it relates to its neighbours, which concepts
it serves, anything a newcomer must know, such as frozen files under verification/).

**Step 4. File notes and symbol notes** (Sonnet, in parallel batches by block). Every indexed
file: 3 to 6 sentences. Symbols: every declaration in `include/sofiaflow/` with a header
comment block, every app main, every Python function or class used outside its file. Use the
header comment blocks and the [IM] sections; link equations by their tags (`math` field, labels
namespaced by document: IM, SI, LN, CD). One to three sentences each.

**Step 5. Code regions** (Sonnet, in parallel by block). The abstraction ladder of
docs/knowledge-pipeline.md (function, sections that partition the body, groups only in sections
over about 8 lines, standard-form single lines; no level with a single child; flag functions
over 250 lines). Kernels: sections follow the operation order of [IM] and of the order notes in
`docs/math/mirror/<block>.py`, and each section cites its equation. Then run `lantern
fill-regions` so every line is covered, and write real notes for every region it could not
fill from a symbol note (preambles: what is pulled in and why).

**Step 6. Glossary** (Sonnet). From SPEC's Glossary, the parameter list (docs/skeleton/08) and the
terms the notes use: 100 to 200 terms, one-sentence definitions, aliases, links to equations.

**Step 7. Facts** (deterministic, a small plugin `docs/lantern/lantern_plugin.py` on your
branch): run-file parameters from docs/skeleton/08 with key, type, units, default and range, on
the symbols that read them; equation tags per line (from check_tags.py and trace_table.py
output, run read-only); the packet that created each file (docs/skeleton/04); frozen status of
files under verification/. Facts only, no prose.

**Step 8. Verification of every written note** (Sonnet, a separate pass by agents that did not
write the notes). Check each claim against the code: what is computed, inputs and outputs,
conventions, error behaviour, which library is called, equation links. Classify correct, fixed,
or not verifiable from the code (rewrite to what the code shows). Mark each note with
`verified: {by, skill, result}`. Then remove duplicate levels (a region that restates its parent).
On vesuvius this pass rewrote 35 percent of the notes; do not skip it or sample it.

**Step 9. Build and look.** `lantern build-db` (with [IM] as the math directory; the other math
documents are listed for the page work, section 8), `lantern build`, and screenshots of the
overview, two stages, a group, a kernel file with its margin notes, a function, the Architecture
view and the Files view (Lantern's screenshot helper, read-only mounts only). Judge them; fix the
knowledge where the page shows a problem with it; report page problems, do not fix the page.

## 6. Models and batches

- Opus: concepts, flows, layers (steps 1 and 2), and the final review of the report.
- Sonnet: folders, file and symbol notes, regions, glossary, verification (steps 3 to 6 and 8),
  in parallel subagents of about 10 to 20 files each, grouped by block, each given these
  instructions' sections 2 to 4 and its file list.
- Haiku: mechanical extraction only (lists, tables, counts), never notes.
- A subagent writes only its own files; you merge and validate. Check a sample of each batch
  yourself before accepting it.

## 7. Provenance and freshness

- Every item carries provenance as in Lantern's README: model, skill name and version (use
  `sofia-<step>-<date>`), date, input hashes, reviewed null.
- Record in `docs/lantern/project.json` the commit described and the compile commands used.
- To update after Sofia Flow moves on: fetch, move `lantern` onto the new accepted commit
  (rebase is fine: the branch holds only docs/lantern), run `lantern reanchor`, `lantern
  check`, and regenerate only stale items (changed hashes), then the verification pass on those.

## 8. What the page needs that Lantern does not have yet (report, do not build)

- Output that scales (a folder with per-view chunks instead of one HTML file).
- Several math documents ([IM], [SI], [LN], [CD], notes) with namespaced labels.
- The written record as link targets (decisions, packets, reviews).
- Partitions (oracle files and their context rules) in the page and in any context builder.

## 9. Report

Under 400 words, plus tables in `docs/lantern/REPORT.md` on your branch:
- commit described, compile commands used, files and symbols indexed, parse failures;
- coverage: files with notes, symbols with notes, lines in regions, regions written vs auto;
- verification counts (correct, fixed, not verifiable) with examples of the fixes;
- findings: disagreements between skeleton, comments, [IM] and code; layer breaks; files with no
  clear concept; each with file and line;
- page problems seen in the screenshots;
- cost per step (tokens and time), and what to change in these instructions.

## Open points for the owner

1. Where the knowledge files live once they are good (branch `lantern` of Sofia Flow, a separate
   repository, or docs/lantern on `claude` through a packet).
2. Whether the written record (decisions, reviews, dossiers, packets) is indexed in the first
   version or later.
3. Whether the oracle partition rule in section 2 is enough, or whether the knowledge for
   verification/ should be written by a separate agent that never sees implementation notes.
