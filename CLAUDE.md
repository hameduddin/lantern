# Lantern: notes for Claude

Lantern is the owner's own code-exploration and audit tool: index a repository, build a knowledge
database, render one self-contained HTML page. Read README.md first; docs/knowledge-pipeline.md holds the
plan and docs/knowledge-agent-instructions.md the instructions for the agent that writes knowledge.

## Standing rules

- **Lantern's code is generic.** No project name, namespace, path, folder, file name, macro, library
  list, label or equation is written into Lantern's code to make one project work. Anything a project
  needs that Lantern cannot find out by itself (from the index, the files or the knowledge) goes into
  lantern.toml ([conventions], [math], [modules], [paths], ...) with defaults that suit any project,
  and is documented in README.md. A fix found on one project (vesuvius, Sofia Flow, a test repository)
  is made as a rule that holds for every project; the project only supplies examples. Before
  committing, read the diff for project-specific names.
- Defaults may name widely used libraries and tools (MPI, PETSc, Catch2, ...) because they help every
  project that uses them; they are always extendable from lantern.toml.
- The page reads only the knowledge database. Knowledge (concepts, notes, regions) lives in the
  described project's repository, never in Lantern.
- No em dashes. Plain, precise language in UI text and docs; no analogies.
- Judge UI work by screenshots before reporting it.
- Tests: `python3 -m unittest` from the repository root.
- Commit when asked or as part of an agreed task; never push (the owner pushes).
- Sofia Flow is read-only for Lantern work.
