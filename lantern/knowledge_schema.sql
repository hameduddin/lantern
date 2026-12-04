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
