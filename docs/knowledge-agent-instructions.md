# Building a project's knowledge database: instructions for the knowledge agent

Draft 4, 2026-12-03. Generic; written with Sofia Flow as the next project after vesuvius. The agent
works autonomously: nothing here waits for a person to review or confirm. Every judgement the agent
makes is backed by evidence and checked by tests it runs itself (sections 5 and 6), and the report
says what each test gave. Read Lantern's README.md (formats, commands, schema) with this.

## 1. What is built, from what

```
project repository (code, build files, docs, math notes, tests, history)
   -> lantern index     -> index database        facts extracted by tools, no judgement
   -> the agent         -> knowledge files       judgement, backed by evidence from the index
   -> lantern build-db  -> knowledge database    index + knowledge + checks, queryable
   -> lantern build     -> the page
```

The index database is the agent's ground truth about the code: which files and symbols exist,
where each starts and ends, what calls, includes and uses what. The knowledge files add what tools
cannot know: what the parts mean, how they group into ideas, why they are as they are. Knowledge
never contradicts the index; when it seems to, the index is right or the index is broken, and
either way it goes in the report.

## 2. Inputs to consider

Gather all of these before writing anything. Each is evidence for some part of the knowledge.

| Input | Where | What it tells you | Used for |
| --- | --- | --- | --- |
| Index database | `lantern index` output | files, symbols with extents and signatures, calls, includes, uses, statements | everything: coverage, graphs, regions, checks |
| Entry points | `main` functions, scripts with a main block, the project's run commands | where execution starts | the order of stages (5.1, signal A) |
| Example runs | case or input files, examples, test inputs, run scripts | which paths real runs take, which options matter | stages, flows, parameters |
| Build system | CMakeLists, targets, libraries, presets, compile commands | which files are compiled together, as which library or program | groups (signal C), layers |
| Code text | headers and sources, header comments, docstrings | declared intent, contracts, equation tags | notes, regions |
| Namespaces and names | the index (qualified names) | the authors' own grouping | groups (signal C) |
| Folder structure | the file tree | the authors' physical grouping | groups (signal C), the Files view |
| Specification, plan, design docs, README | the project's documents | intended structure, vocabulary, the authors' own diagrams | stages and names (signal D) |
| Mathematical notes | LaTeX sources, label tables, tag tables | what each part computes, in which order | stages of numerical code, math links, region order |
| Tests and verification | test files, tags, references | what each part must do; which parts are tested together | groups (signal E), notes, facts |
| Version history | `git log --name-only` | files that change together | groups (signal F) |
| Written record | decisions, reviews, logs | why things are as they are | notes (cited by id), findings |
| Project rules | the project's agent instructions | what the agent may touch, independence rules, naming | section 3 |
| Glossary, parameter lists | the project's documents | vocabulary, inputs with units and ranges | glossary, facts |

## 3. The index database

Build it first: `lantern index <repo> --db <name>.index.sqlite` with `docs/lantern/lantern.toml`
(languages, a copy of the build's compile commands, excludes for vendored code, build trees and
data files, the paths of each language to index). Check its coverage before anything else: every
source file that should be indexed is in `files`, and files that failed to parse are listed and
fixed in the configuration or reported.

Tables (read with SQLite; schema in Lantern's README):
- `files`: path, language, text, sha256, line count, module.
- `symbols`: key, qualified name, kind (function, method, class, struct, field, variable, macro,
  namespace, ...), file, start and end line, signature, documentation comment, code hash.
- `relationships`: `calls`, `includes`, `uses` between symbols and files, with the site
  (file, line). The call graph, the include graph and the use graph come from here.
- `occurrences`: every reference to a symbol, with the enclosing symbol.
- `statements`: statements per function with kind, extent and parent (for regions and
  standard-form line notes).
- `modules`, `commits`, `facts` (from the project plugin).

What it is used for:
- Coverage: the list of files and symbols that must have knowledge; `lantern check` compares the
  knowledge with it.
- Evidence for concepts and layers (section 5): call order from entry points, graphs for
  clustering, coupling between candidate groups.
- Flows: which calls cross between two concepts, and the types in those calls' signatures (what
  data passes).
- Regions: symbol extents and statements give the boundaries; regions never cut a statement.
- Checks: every name a note mentions exists; every claim about who calls what matches
  `relationships`.
- Keys: knowledge refers to symbols by their key or qualified name (`name@path` when the same
  name is defined in several files), never by line number alone.

When the code moves on, re-index, then `lantern reanchor` and `lantern check`; regenerate only
what is stale.

## 4. Isolation and independence

- Own clone and branch at the project's latest accepted commit; commit only there; never merge,
  push, or write into other branches, clones, build directories or the project's records; run
  none of the project's tools that change state or take locks; do not build the project.
- Knowledge describes the implementation. If the project has an agent or partition that must not
  see the implementation, keep all knowledge material away from what it reads, and describe that
  partition's files without restating its expected values. Use nothing from other projects as
  input.

## 5. Concepts: stages, groups and flows

There is no method that is right by construction: concepts are a judgement about what the code is
for. What can be made reliable is the process: derive candidates from several independent signals,
choose the structure they support, and accept it only when it passes measurable tests.

### 5.1 Signals (compute them; most are queries on the index database)

- **A. Execution order.** From each entry point, walk the call graph in call-site order (line
  order within each function, depth first, a few levels deep), and also follow one or two example
  runs through it. The sequence of large subtrees a run passes through is the candidate list of
  stages, in order (read settings, set up, compute, analyse, write). Where several entry points
  exist, the stages are the union, and the programs are the inputs and outputs around them.
- **B. Data flow.** For each call that crosses between candidate parts, the types of its arguments
  and result (from signatures). The types that pass between stages name the flows (matrices,
  fields, eigenpairs, statistics).
- **C. The authors' grouping.** Build targets and libraries, namespaces, folders. Each is a
  partition of the files; where they agree, they are strong evidence for a group.
- **D. The documents.** The specification's and design documents' structure, their diagrams, the
  chapters of the mathematical notes. These give names and the intended structure.
- **E. Tests.** Which files the same test files exercise (from calls of the tests into the code).
- **F. Change coupling.** Pairs of files that change together often in history.
- **G. Graph clusters.** Community detection (for example Leiden or Louvain) on the file graph
  weighted by calls, includes and uses, with change coupling added: cohesive sets of files.

### 5.2 Procedure

1. Compute the signals and save them (`docs/lantern/evidence/`, generated, not versioned; the
   scripts are versioned).
2. Stages from A, named with D's vocabulary. Groups inside each stage from G, cross-checked with C
   and E. Groups are named for the role they play, not for the folder.
3. Every file in exactly one leaf concept. Tests, verification and tools in their own stages,
   joined by flows to what they exercise or generate. Inputs and outputs of the program at the top
   level beside it.
4. Flows from B, labelled with the data that passes, one per pair of concepts with substantial
   traffic.
5. Write the titles and descriptions only after the structure passes 5.3.

### 5.3 Acceptance tests (all automatic; iterate until they pass, report the numbers)

1. **Coverage.** Every indexed file in one leaf; nothing in "not placed".
2. **Size.** 2 to 9 children per concept; no concept with a single child; depth at most 4.
3. **Order.** Stages are ordered consistently with signal A: a stage's code is reached in a run
   before the next stage's (allowed exceptions are listed with reasons).
4. **Cohesion.** Each group has more internal than external weight in the graph of G; the
   partition's modularity is reported, and no group is below a stated floor.
5. **Flow evidence.** Every flow corresponds to real calls or data passing in the index; every
   pair of sibling concepts with heavy traffic has a flow.
6. **Agreement with the authors.** Each stage and group is compared with signals C and D; where
   it departs from them, the reason is written in the report.
7. **Blind round trip.** A fresh agent that has seen none of your work gets only the concept
   titles and descriptions and the file notes, and assigns each file to a concept. Agreement with
   your assignment must be at least 90 percent; every disagreement means a description is unclear
   or a file is misplaced; fix and repeat.
8. **Independent proposal.** A second agent derives a tree from the same evidence without seeing
   yours. Compare the two (adjusted Rand index over the file assignment, and matching of stage
   lists). Differences are resolved by the evidence and the decisions are recorded.

## 6. Layers

From the include and call graphs of the index: collapse strongly connected components, assign
levels by longest path from the bottom, then merge levels into layers that match the project's
stated dependency rules (and any tool that enforces them). External libraries as an external layer
mapped by include prefixes; tests, verification and tools as side layers. Tests: every file in one
layer; every upward dependency (layer break) listed with its sites, never hidden by reshaping the
layers; layer count within the size budget; the blind round trip of 5.3 applied to layers too.

## 7. Notes and regions

1. **Pilot first.** Take 3 to 5 files of different kinds (a numerical kernel, a program, a header
   of declarations, a test, a script) through steps 2 to 5, build the page, take screenshots, and
   judge them against section 8. Fix the instructions given to subagents until the pilot is clean;
   then scale.
2. **Folders.** Every folder: title, one-sentence summary, a short description.
3. **File and symbol notes.** Every indexed file (3 to 6 sentences); every public declaration,
   program entry point and script function used outside its file (1 to 3 sentences). Use the
   documentation comments in `symbols`, the math notes, and the call graph (what it is called by,
   what it calls). Test cases are named by their test-case string and tags.
4. **Regions.** The abstraction ladder (function, sections that partition the body, groups only in
   sections over about 8 lines, standard-form single lines from `statements`); no single-child
   level; flag functions over 250 lines; numerical kernels follow the operation order of the math
   notes and cite equations. Then `lantern fill-regions` (a second run must change nothing) and a
   written note for each region it could not fill. Comments extend the region they describe.
5. **Glossary** from the project's glossary, parameter lists and the notes' terms.
6. **Facts** through a plugin on the agent's branch: input parameters with type, units, default and
   range on the code that reads them; equation tags per line from the project's tag tools (read-only);
   frozen and generated status.
7. **Cross-checks.** If the math notes map symbols to code names, every code name occurs in the
   file its section names; every equation tag resolves; every name a note mentions exists in the
   index. Misses are findings.
8. **Verification of every written note** by agents that did not write it: each claim against the
   code and the index (what is computed, inputs and outputs, conventions and signs, error behaviour,
   libraries, callers and callees). Classify correct, fixed, not verifiable (rewrite to what the
   code shows); mark `verified`; remove levels that restate their parent.
9. **Build and look.** `lantern build-db`, `lantern build`, screenshots of every view and level;
   then a small-model agent crawls the page for sloppy spots. Fix knowledge problems; report page
   problems.

Coverage targets at the end (checked by `lantern check` against the index): every file in one
concept, one layer, one folder; every file and public symbol with a written note; every line in a
region; no region whose note is only generated, except copies of a written symbol note.

## 8. Language

The project's naming and notation rules. Plain, precise technical language for a reader who knows
the science but not this code; never baby talk, analogies or cute titles; titles say what the part
does. No em dashes. No quotes around names; write the name or a `[[link]]`. A note never repeats
the code or its own title.

## 9. Models, batches, provenance, freshness

- Strongest model: signals interpretation, concepts, layers, the round-trip and second-proposal
  comparisons. Mid model: notes, regions, glossary, verification, in parallel batches of 10 to 20
  files by group, each subagent writing only its files. Small model: extraction and the crawl.
- Estimate the cost per step before running it; read every subagent's diff and what it says it
  did not check.
- Provenance on every item (model, skill and version, date, input hashes); the commit described and
  the compile commands used in `project.json`.

## 10. Report

`docs/lantern/REPORT.md` on the branch: the project facts found (commit, rules, authoritative
documents, independence rules, build configuration); index coverage and parse failures; the
signals and the acceptance test results of 5.3 and 6 with numbers; coverage; verification counts
and examples; findings (documents vs code, layer breaks, unclear files), each with file and line;
page problems; cost per step; what Lantern lacks for this project; what to change here.

## 11. What the vesuvius run taught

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
