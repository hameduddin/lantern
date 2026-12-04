"""'lantern prepare': the input package of the knowledge agent (phase 1 of section 7 of
docs/knowledge-agent-instructions.md).

The package is written from the index database, git and the repository's files, without judgement:

    MANIFEST.json   what each part is, input and output hashes per part, the commit, tool versions
    index.sqlite    the index database, with index.log
    skeleton/       inventory, declarations, dependencies and cycles, entry points and run paths,
                    types crossing modules, candidate edges the index lacks, long-function outlines
    build/          targets, tests and generated files (CMake File API, CTest) when a build tree exists
    docs/           document sections, the paths and code names documents mention (resolved or not),
                    LaTeX labels with their text, code lines that cite a label, records
    history/        per file its commits without mass commits, and the records and documents naming it
    tests/          test cases with names and tags, what each calls, reference files used
    evidence/       graph clusters, change coupling, test co-coverage, centrality, utility hubs
    digest/         a ranked summary capped near a token budget, with pointers into the data
    stats.json      project statistics
    estimate.json   items and estimated tokens per step

checks/ and packs/ (phase 2) are listed in MANIFEST.json as not built yet.
"""


def prepare(*args, **kwargs):
    from lantern.prepare.run import prepare as run

    return run(*args, **kwargs)
