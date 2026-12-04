# Related research and tools (survey of 2026-12-03)

Collected by four small-model agents with web search on 2026-12-03, then skimmed paper by paper by three more
(full text where arXiv has HTML, else abstract and PDF), which confirmed titles, authors and venues and checked
the first survey's claims. Every number is the authors' own claim; several papers have internal inconsistencies
(noted below).

## What exists

- No open tool builds what Lantern builds: a role-named concept tree over a codebase, layered margin notes,
  verified notes and links from code to the equations of LaTeX notes. Closest: CodeWiki (top-down module tree
  and repository documentation), RepoSummary (features mapped to files with traceability), Graphify and
  codebase-memory-mcp (code knowledge graphs for LLMs), math-trace (equations to code, tests and results).
- The concept tree is the old "concept assignment problem" (Biggerstaff, Mitbander, Webster, ICSE 1993:
  mapping human concepts to the code that implements them).

## Ideas to adopt

0. Top down from the goals, then a reflexion model (Murphy, Notkin, Sullivan, "Software reflexion models:
   bridging the gap between source and high-level models", FSE 1995; TSE 2001): deduce the intended structure from
   the library's stated goals, map the code onto it, list convergences, divergences and absences, and revise the
   structure until the mapping fits. Brooks (1983) describes comprehension the same way: hypotheses from the
   domain, checked against beacons in the code. This is step 5 of the knowledge-agent instructions.

1. Deterministic structure, LLM naming: keep the dependency graph and clustering deterministic and let the
   model name and assign groups, then recheck uncertain boundary files against evidence (ASNER 2026, SemRef
   2026, the ROS 2 blueprint paper 2026). Matches the instructions' "documents lead, index confirms".
2. Score the concept tree against a deterministic baseline (folders, graph clusters) and against hand-labelled
   groups for two or three small test repositories, with MoJoFM and a2a together (each alone is weak) plus the
   adjusted Rand index (Garcia et al. ICSE SEIP 2015; SemRef; ASNER). Use this when we test on public repos.
3. Traceability scores for concept to file links: coverage of the project's documented features and file-level
   recall (RepoSummary 2025).
4. Mechanical hallucination checks, no LLM judge: every named entity in a note resolves in the index
   (DocAgent's "existence ratio", ACL 2025 demo: 95.7 percent with its pipeline vs 61.1 percent plain), and
   every cited file:lines range exists and overlaps the code it describes (citation-grounded comprehension,
   arXiv 2512.12117). Add both to lantern check.
5. Document in dependency order (strongly connected components condensed, then topological order; DocAgent) and
   build parent summaries from child summaries (CodeWiki, RepoAgent); one shared memory across batch agents to
   avoid contradictory descriptions (MemDocAgent 2026). Our state file and style card play that role.
6. Context budget by graph ranking (aider's repo map: PageRank over the file graph within a token budget); fits
   the digests of lantern prepare.
7. Rubric from the project's own documents (CodeWikiBench); for scientific code, the paper and the math notes
   are the rubric.
8. Two lenses per stage, control flow and data flow (Pennington 1987); a concept may span files (Letovsky and
   Soloway 1986, delocalized plans); backward slices from an output (a residual, an eigenvalue) as "what produces
   this" groups (specification-driven slicing, Canfora and Cimitile).
9. Cheap cross-checks only, not structure: formal concept analysis (Siff and Reps 1997; Lindig and Snelting
   1997, whose lattices were unreadable on real code) and identifier topic clustering (Kuhn et al. 2007; LDA is
   sensitive to preprocessing, Binkley 2014) flag groupings the model made that the identifiers do not support.

## Corrections and additions from the skim

- math-trace is not an equation-to-code linker in our sense: it reproduces one mathematical result (Lean statement,
  SymPy checks of constants, pinned hashes) and checks transcription and arithmetic. Lantern's math links still
  have no direct precedent.
- Garcia et al. ICSE SEIP 2015 could not be read (PDF came back as binary); not verified.
- SARIF is ESEC/FSE 2023, 9 ground-truth projects plus a 900-project extension (23 labelled); its ablation shows
  that removing folder structure or code text lowers accuracy, so fusing signals matters.
- SemRef: the model verifies candidate moves found by dependency checks instead of rewriting freely; code public
  (Zenodo); cheap (Chromium about 2.72 USD with GPT-4o-mini); Llama 3.3 failed on the largest projects.
- ASNER: boundary files move only with traceable evidence; code not public.
- CodeWiki: overall 68.79 vs DeepWiki 64.06 confirmed; C/C++ 53.24 confirmed, the DeepWiki C/C++ figure not.
- DocAgent: existence ratio 95.74 vs 61.10 percent confirmed, but the raw counts in the paper do not reproduce
  the ratios; recompute rather than trust.
- RepoSummary: Java only; its LLM-judge agreement is weak (kappa about 0.07).
- Citation-grounded comprehension: the 2 to 19 percent spread holds, but the headline "zero hallucinations"
  contradicts its own tables.
- Theory of Code Space: a benchmark that probes an agent's architecture beliefs as JSON maps during exploration;
  no hallucination rate as first reported.
- Repository Intelligence Graph (SPADE): a deterministic build and test graph from the CMake File API and CTest
  metadata, given to agents as context; accuracy up 12.2 percent, time down 53.9 percent, mostly synthetic repos.
- RepoDoc: impact propagation for incremental regeneration (update time down 73 percent); coverage 53.13 vs
  CodeWiki 40.09 percent.
- MemDocAgent: shared repository memory with read, write, verify actions across agents; code public.
- Code of Theseus: rebuilding a library from recovered designs as an external check; module F1 0.54 to 0.63.
- ArchAgent: token-balanced groups with 10 percent overlap for summarising large repositories.
- CodeGraph (CIKM 2026): labels grounded in Wikidata, but human agreement on labels is very low (Fleiss kappa
  0.153), a warning about free-form concept labels.
- Older foundations (Biggerstaff 1993, Letovsky and Soloway 1986, Kuhn et al.) give framing, not measured
  results; Siff and Reps' concept lattices did not terminate on some programs.
- The fetch of MemDocAgent's page reported "instructions asking for a formatted report"; a check of the raw HTML
  (2026-12-03) found no hidden or injected text: the matches were arXiv's own CSS and error-reporting footer and
  the paper's published system prompts (its Appendix A.2), quoted as content. Benign, but it shows why repository
  and paper text is data, never instructions (as in the knowledge-agent instructions).

## More ideas to adopt (from the skim)

10. Build graph from the CMake File API and CTest metadata in `lantern prepare` (the package's `build/`), as RIG.
11. Incremental regeneration by impact propagation over the dependency graph (RepoDoc), for `--since`.
12. Moves between concepts are proposed by checks and verified by the model with evidence, never free rewrites
    (SemRef, ASNER): the rule for revising the concept tree after the step 6 tests.
13. STATE.md doubles as the agent's checkable architecture belief (Theory of Code Space): the concept tree and
    layers at each step are compared with the index.
14. For testing on public repositories, an ablation in the SARIF style: drop one signal at a time (documents,
    folders, run order) and see how the concept scores move.

## Elephant-Goldfish Model (Google, read 2026-12-03)

Read from the plugin's own source (github.com/google/elephant-goldfish-model, v0.1.1, Apache-2.0, installed locally);
its idea comes from Dave Rensin's article "Elephants, Goldfish, and the New Golden Age of Software Engineering"
(cited by the plugin, not read). The Elephant holds the whole project context and drafts a document; Goldfish
reviewers are fresh subagents with no conversation history, given only the document and an explicit reading list.
Each Goldfish has one persona (naive reader, skeptical architect, design critic, codebase details, structure, style,
implementation readiness). The naive reader paraphrases first: "a wrong paraphrase is a finding", which catches
documents whose terms are all defined but whose parts do not connect. The Elephant then classifies each finding as
fix or contest. A drift report compares documents with the current code. Its own FAQ admits the gains are
unmeasured. Adopted as an idea, not its tools: section 5.4 of docs/knowledge-agent-instructions.md and the goldfish
checks in steps 5b, 6, 12, 14 and 15.

## Pitfalls reported

- Most results are self-reported with LLM judges; some numbers are internally inconsistent.
- Coverage of C and C++ is weaker than of Python and Java (CodeWiki: 53.2 on C/C++).
- Plain prompting invents entities at high rates; small local models hallucinate more (2 to 19 percent in one
  study).
- MoJoFM rewards many small clusters; a2a separates techniques poorly.
- No evaluation on numerical C++ or Python science codes was found: Lantern needs its own check (hand-labelled
  groups for one small scientific repository).

## Libraries worth using

| Need | Library | Licence | Note |
| --- | --- | --- | --- |
| precise C++ index | scip-clang, SCIP | Apache-2.0 | already an option in lantern index |
| fast parsing, Python and fallback | tree-sitter | MIT | |
| graph clustering | leidenalg on igraph; Infomap | GPL; Infomap GPL or licence on request | Infomap's flow clustering may suit data-flow groups |
| change coupling | PyDriller | Apache-2.0 | easiest from our scripts; code-maat (GPL) as reference |
| clones | jscpd | MIT | for duplicate detection in lantern prepare |
| function complexity | lizard | (licence to check) | ranking regions and long functions |
| equations to code | math-trace | MIT | v0.1, Python 3.13; compare with our math links |
| code property graphs | Joern | Apache-2.0 | heavy; only if we need data-flow slices |

GPL libraries are fine for a local tool run as separate processes; check before bundling.

## References (as reported; links in the agents' reports)

Architecture recovery: Garcia et al. ICSE SEIP 2015; TSE 2017 (dependencies and recovery); ARCADE (ESEC/FSE
2020); Sarhan et al. module clustering survey (arXiv 2012.01057); SARIF (arXiv 2311.04643); SemRef (arXiv
2607.23774); ASNER (arXiv 2610.36894); ArchAgent (arXiv 2601.13007); ClassLAR (arXiv 2512.15980); Code of Theseus
(arXiv 2610.20068); ROS 2 recovery (arXiv 2602.18644).
Repository documentation: RepoAgent (arXiv 2402.16667); DocAgent (arXiv 2504.08725); CodeWiki (arXiv
2510.24428); RepoSummary (arXiv 2510.11039); citation-grounded comprehension (arXiv 2512.12117); hierarchical
summarization with local LLMs (arXiv 2501.07857); MemDocAgent (arXiv 2605.14563); RepoDoc (arXiv 2604.26523);
HCAG (arXiv 2603.20299); CodeGraph (arXiv 2609.29474); Theory of Code Space (arXiv 2603.00601); aider repo map;
DeepWiki and deepwiki-open; Google Code Wiki.
Foundations: Brooks 1983; Letovsky and Soloway 1986; Pennington 1987; Biggerstaff et al. 1993; Lindig and Snelting
1997; Siff and Reps 1997/1999; Kuhn, Ducasse, Girba 2007; Binkley and Heinz 2014; Poshyvanyk et al. TOSEM 2013;
Dit et al. feature location survey 2013; Fontana et al. design pattern survey 2013.
