# Related research and tools (survey of 2026-12-03)

Collected by four small-model agents with web search on 2026-12-03, from abstracts, repository pages and search
summaries; most full texts were not read and the newest arXiv entries were not checked independently (arxiv.org
is not reachable from this machine's sandbox). Treat every number as the authors' own claim.

## What exists

- No open tool builds what Lantern builds: a role-named concept tree over a codebase, layered margin notes,
  verified notes and links from code to the equations of LaTeX notes. Closest: CodeWiki (top-down module tree
  and repository documentation), RepoSummary (features mapped to files with traceability), Graphify and
  codebase-memory-mcp (code knowledge graphs for LLMs), math-trace (equations to code, tests and results).
- The concept tree is the old "concept assignment problem" (Biggerstaff, Mitbander, Webster, ICSE 1993:
  mapping human concepts to the code that implements them).

## Ideas to adopt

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
