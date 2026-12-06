-- Lantern knowledge database: the index tables (copied from 'lantern index') plus the knowledge
-- (docs/lantern in the project repo), the math notes, links, provenance and facts.
-- Written by 'lantern build-db'; read by 'lantern build'. Every row names its target by a stable id:
-- top, concept:<id>, flow:<from>><to>, layer:<id>, folder:<path>, file:<path>, file:<path>:<line>,
-- symbol:<qualified name>@<path>, region:<path>:<a>-<b>, eq:<label>.
-- The item columns hold each knowledge item as written (JSON, without its provenance).

CREATE TABLE knowledge_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Who or what wrote each knowledge item, from what, and whether a person has reviewed it.
CREATE TABLE provenance (
    target       TEXT NOT NULL,
    kind         TEXT NOT NULL,          -- project, concept, flow, layer, file, symbol, region
    model        TEXT,
    prompt       TEXT,                   -- skill or prompt name
    version      TEXT,
    generated_on TEXT,                   -- date
    inputs       TEXT,                   -- JSON: {target id: sha256 of that input}
    reviewed_by  TEXT,
    reviewed_on  TEXT,
    extra        TEXT                    -- JSON: the other provenance fields (reanchored, ...)
);
CREATE INDEX provenance_by_target ON provenance(target);

CREATE TABLE project_note (
    target  TEXT PRIMARY KEY,            -- 'top'
    title   TEXT,
    plain   TEXT,
    item    TEXT NOT NULL
);

CREATE TABLE concepts (
    target      TEXT NOT NULL,
    id          TEXT NOT NULL,
    seq         INTEGER NOT NULL,        -- position in concepts.json
    parent      TEXT,
    title       TEXT,
    plain       TEXT,
    analogy     TEXT,
    sort_order  REAL,
    math        TEXT,                    -- JSON list of labels
    item        TEXT NOT NULL
);

CREATE TABLE concept_members (
    concept_id  TEXT NOT NULL,
    path        TEXT NOT NULL,
    seq         INTEGER NOT NULL
);

CREATE TABLE flows (
    target  TEXT NOT NULL,
    seq     INTEGER NOT NULL,
    src     TEXT,
    dst     TEXT,
    label   TEXT,
    item    TEXT NOT NULL
);

CREATE TABLE layers (
    target      TEXT NOT NULL,
    id          TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    title       TEXT,
    plain       TEXT,
    analogy     TEXT,
    sort_order  REAL,
    side        INTEGER,
    external    TEXT,                    -- JSON: library -> include prefixes
    item        TEXT NOT NULL
);

CREATE TABLE layer_members (
    layer_id  TEXT NOT NULL,
    path      TEXT NOT NULL,
    seq       INTEGER NOT NULL
);

-- current_sha256 is what the described text hashes to now; stale = 1 when sha256 differs from it.
CREATE TABLE file_notes (
    target          TEXT NOT NULL,
    path            TEXT PRIMARY KEY,
    plain           TEXT,
    math            TEXT,
    sha256          TEXT,
    current_sha256  TEXT,
    stale           INTEGER NOT NULL DEFAULT 0,
    item            TEXT NOT NULL
);

CREATE TABLE symbol_notes (
    target          TEXT NOT NULL,
    key             TEXT PRIMARY KEY,        -- as written: qualified name or name@path
    qualified_name  TEXT NOT NULL,
    path            TEXT,
    symbol_id       INTEGER,                 -- the indexed symbol it describes (NULL: none matches)
    plain           TEXT,
    math            TEXT,
    sha256          TEXT,
    stale           INTEGER NOT NULL DEFAULT 0,
    item            TEXT NOT NULL
);

CREATE TABLE regions (
    target          TEXT NOT NULL,
    path            TEXT NOT NULL,
    seq             INTEGER NOT NULL,        -- position in the file's list (parents refer to it)
    start_line      INTEGER,
    end_line        INTEGER,
    kind            TEXT,
    title           TEXT,
    plain           TEXT,
    math            TEXT,
    parent_seq      INTEGER,
    sha256          TEXT,
    current_sha256  TEXT,
    stale           INTEGER NOT NULL DEFAULT 0,
    item            TEXT NOT NULL
);
CREATE INDEX regions_by_path ON regions(path, start_line);

-- Concept and layer members that are not indexed (README.md, scripts): their text as read.
CREATE TABLE extra_files (
    path      TEXT PRIMARY KEY,
    sha256    TEXT,
    text      TEXT                      -- NULL when the file could not be read
);

-- The math notes: labels from the .tex files, numbers from the .aux, anchors.tsv rows, and the
-- [IM label] tags found in the code.
CREATE TABLE math_labels (
    label     TEXT PRIMARY KEY,
    kind      TEXT NOT NULL,            -- equation or section
    env       TEXT,
    body      TEXT,
    title     TEXT,                     -- section title (sections)
    section   TEXT,                     -- enclosing section title (equations)
    tex_file  TEXT
);
CREATE TABLE math_aux (
    label   TEXT PRIMARY KEY,
    number  TEXT,
    page    TEXT,
    dest    TEXT
);
CREATE TABLE math_anchors (
    seq      INTEGER NOT NULL,
    label    TEXT NOT NULL,
    symbols  TEXT,                      -- JSON list of qualified names
    path     TEXT,
    note     TEXT
);
CREATE TABLE im_tags (
    label  TEXT NOT NULL,
    path   TEXT NOT NULL,
    line   INTEGER NOT NULL
);

-- References in the written text: [[name]] (kind ref) and backticked names that resolve (kind auto).
CREATE TABLE links (
    src   TEXT NOT NULL,                -- target id of the text that holds the reference
    name  TEXT NOT NULL,
    dst   TEXT,                         -- target id, NULL when it resolves to nothing
    kind  TEXT NOT NULL
);

-- Facts about any target from any producer (knowledge files, the index plugin, SymPy runs,
-- coverage, review findings, ...).
CREATE TABLE facts (
    id            INTEGER PRIMARY KEY,
    target        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    payload       TEXT,                 -- JSON
    source        TEXT,
    produced_at   TEXT,
    input_sha256  TEXT
);
CREATE INDEX facts_by_target ON facts(target);

CREATE VIRTUAL TABLE search USING fts5(target UNINDEXED, kind UNINDEXED, title, body);

CREATE VIEW stale_items AS
    SELECT 'file' AS kind, target, path, sha256, current_sha256 FROM file_notes WHERE stale = 1
    UNION ALL SELECT 'symbol', target, path, sha256, NULL FROM symbol_notes WHERE stale = 1
    UNION ALL SELECT 'region', target, path, sha256, current_sha256 FROM regions WHERE stale = 1;

CREATE VIEW unreviewed_items AS
    SELECT target, kind, model, prompt, version, generated_on FROM provenance WHERE reviewed_by IS NULL;

CREATE VIEW functions_without_regions AS
    SELECT s.id, s.qualified_name, f.path, s.start_line, s.end_line, s.end_line - s.start_line + 1 AS lines
    FROM symbols s JOIN files f ON f.id = s.file_id
    WHERE s.kind IN ('function', 'method', 'constructor', 'destructor') AND s.is_defined = 1
      AND NOT EXISTS (SELECT 1 FROM regions r WHERE r.path = f.path AND r.kind = 'function'
                      AND r.start_line <= s.end_line AND r.end_line >= s.start_line);

CREATE VIEW unresolved_links AS
    SELECT src, name, kind FROM links WHERE dst IS NULL;

-- Data for readability (lantern/readability.py).
-- symbol_math: the \codemap tables of the math notes, one row per code identifier of a file section.
-- identifier is as written (opt.tol, NeutralOptions::ds, cb for cb[a][b]); short is its last component.
-- math is the LaTeX of the symbol (a math-mode fragment, rendered by the page); symbol_cell is the whole
-- Symbol cell; paired = 1 when the cell's symbols were matched one to one with the identifiers of the row.
-- role: primary, related (inside parentheses), part (an operand after = or a product).
-- found: exact (the identifier is in the file), member (its last component is), companion (it is in
-- the file next to it, foo.hpp for foo.cpp), none (nowhere in that file), nofile (the section names no
-- indexed file).
CREATE TABLE symbol_math (
    id           INTEGER PRIMARY KEY,
    path         TEXT,                   -- the indexed file (the section's own path when none matches)
    sec_path     TEXT,                   -- as written in \filesec
    label        TEXT,                   -- the section label (core.chebyshev)
    identifier   TEXT NOT NULL,
    short        TEXT NOT NULL,
    code         TEXT NOT NULL,          -- the whole \code{...} text (domega_dkx(op, kx, ep))
    role         TEXT NOT NULL,
    math         TEXT NOT NULL,
    symbol_cell  TEXT NOT NULL,
    paired       INTEGER NOT NULL,
    meaning      TEXT,                   -- the Type column
    found        TEXT NOT NULL,
    tex_file     TEXT,
    seq          INTEGER NOT NULL        -- order of appearance
);
CREATE INDEX symbol_math_by_path ON symbol_math(path, identifier);

-- Things in the codemap tables that were not turned into rows (a file that is not indexed, a row that
-- is not three cells, an item that names no identifier).
CREATE TABLE symbol_math_problems (
    tex_file  TEXT,
    sec_path  TEXT,
    label     TEXT,
    kind      TEXT NOT NULL,             -- codemap, file, row, skipped
    detail    TEXT
);

-- One row per (file, identifier): the primary row first, then the related, then the first written.
CREATE VIEW symbol_math_by_identifier AS
    SELECT path, identifier, short, math, meaning, label, role, found, code, symbol_cell, paired
    FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY path, identifier
                                       ORDER BY CASE role WHEN 'primary' THEN 0 WHEN 'related' THEN 1 ELSE 2 END, seq) AS rn
          FROM symbol_math)
    WHERE rn = 1;

CREATE VIEW symbol_math_unmatched AS
    SELECT path, identifier, code, label, found, tex_file FROM symbol_math WHERE found IN ('none', 'nofile');

-- docs/lantern/glossary.json. aliases: JSON list of [text, case]; math_label and symbol are optional links.
CREATE TABLE glossary (
    target       TEXT NOT NULL,          -- glossary:<id>
    id           TEXT PRIMARY KEY,
    seq          INTEGER NOT NULL,
    term         TEXT NOT NULL,
    aliases      TEXT NOT NULL,          -- JSON: [[text, "exact" or "fold"], ...], the term itself first
    plain        TEXT NOT NULL,
    math_label   TEXT,
    symbol       TEXT,
    item         TEXT NOT NULL
);

-- Where the terms occur in the text fields of the knowledge items (title, plain, analogy, label, ...):
-- the first occurrence of each term per item, the longest match winning an overlap, never inside a
-- backtick code span, a [[link]] or a $math$ span. Offsets are in UTF-16 code units of the field text.
CREATE TABLE glossary_matches (
    target        TEXT NOT NULL,         -- the item that holds the text
    field         TEXT NOT NULL,
    term_id       TEXT NOT NULL,
    offset_utf16  INTEGER NOT NULL,
    length_utf16  INTEGER NOT NULL,
    text          TEXT NOT NULL          -- the matched text
);
CREATE INDEX glossary_matches_by_target ON glossary_matches(target, field, offset_utf16);

-- Boilerplate line spans per file, which the page may fold. kind: include (count = include or import
-- lines), check (error-check wrappers: check(...), PetscCall(...), CHKERRQ(...), small if (ierr) blocks;
-- count = statements), log (fprintf(stderr...), std::cerr, rank 0 prints; count = statements),
-- blank_comment (runs of at least two blank or comment-only lines; count = lines). Spans do not overlap.
CREATE TABLE boilerplate (
    path        TEXT NOT NULL,
    start_line  INTEGER NOT NULL,
    end_line    INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    count       INTEGER NOT NULL
);
CREATE INDEX boilerplate_by_path ON boilerplate(path, start_line);

-- docs/lantern/folders.json: one entry per folder that holds indexed files. item: the entry as JSON.
CREATE TABLE folders (
    path         TEXT PRIMARY KEY,       -- relative to the project root, '.' for the top
    title        TEXT NOT NULL,
    summary      TEXT NOT NULL,
    description  TEXT NOT NULL,
    item         TEXT NOT NULL
);

-- Names of items that have a page, found in the written text: every occurrence, longest first, never
-- inside a code span, math, a [[link]] or a glossary match; existing [[id]] links too (kind link).
-- ref: concept:<id>, layer:<id>, folder:<path>, file:<path>, symbol:<symbols.id>, or the link id.
-- kind: block (stage, group, layer, folder), code (file, folder path, symbol) or link.
CREATE TABLE mentions (
    target        TEXT NOT NULL,
    field         TEXT NOT NULL,
    offset_utf16  INTEGER NOT NULL,
    length_utf16  INTEGER NOT NULL,
    ref           TEXT NOT NULL,
    kind          TEXT NOT NULL,
    text          TEXT NOT NULL
);
CREATE INDEX mentions_by_target ON mentions(target, field, offset_utf16);
-- names that would mention more than one item, so they stay plain text
CREATE TABLE mention_ambiguous (
    name        TEXT NOT NULL,
    candidates  INTEGER NOT NULL
);

-- Reader review notes and status flags, kept strictly separate from generated knowledge.
-- Merged deterministically by id (last updated_at wins; deleted=1 is a tombstone).
CREATE TABLE review_notes (
    id            TEXT PRIMARY KEY,
    target        TEXT NOT NULL,
    reviewer      TEXT NOT NULL DEFAULT 'local',
    status        TEXT,                   -- NULL | 'reviewed' | 'question' | 'suspect' | 'follow_up'
    tags          TEXT NOT NULL DEFAULT '[]',
    body          TEXT NOT NULL DEFAULT '',
    commit_sha    TEXT,
    target_sha256 TEXT,
    line_anchor   TEXT,                   -- optional JSON {start_line, end_line, snippet_sha}
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    deleted       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX review_notes_by_target ON review_notes(target);
CREATE INDEX review_notes_by_status ON review_notes(status);

-- Existing repository documentation files (README, docs/*.md, etc.) rendered as-is in the viewer.
CREATE TABLE project_docs (
    path    TEXT PRIMARY KEY,
    title   TEXT NOT NULL,
    kind    TEXT NOT NULL,                -- 'markdown' | 'text' | 'rst'
    size    INTEGER NOT NULL,
    sha256  TEXT,
    text    TEXT NOT NULL
);

-- Precomputed codebase and knowledge statistics (JSON payloads keyed by section name).
CREATE TABLE statistics (
    key      TEXT PRIMARY KEY,
    payload  TEXT NOT NULL
);

-- Precomputed commit diff summary (at most one row, keyed by 'latest').
CREATE TABLE commit_diffs (
    id          TEXT PRIMARY KEY,
    from_hash   TEXT,
    to_hash     TEXT,
    from_label  TEXT,
    to_label    TEXT,
    computed_at TEXT NOT NULL,
    payload     TEXT NOT NULL
);

-- Persistent guided walkthrough tours (curated in docs/lantern/tours.json or auto-generated).
CREATE TABLE tours (
    id       TEXT PRIMARY KEY,
    seq      INTEGER NOT NULL,
    title    TEXT NOT NULL,
    summary  TEXT NOT NULL DEFAULT '',
    source   TEXT NOT NULL DEFAULT 'curated',
    steps    TEXT NOT NULL
);
