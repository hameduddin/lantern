-- Lantern index schema. Language neutral: every indexer backend loads into these tables.
-- Lines and columns are 1-based; end columns are exclusive (as in an editor selection).

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS projects (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    root       TEXT NOT NULL,          -- absolute path of the repository when indexed
    config     TEXT                    -- the resolved config, as JSON
);

-- One row per indexing run. A database can hold several commits of a project.
CREATE TABLE IF NOT EXISTS commits (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    hash        TEXT NOT NULL,          -- git commit hash of HEAD at index time ('' if not a git repo)
    dirty       INTEGER NOT NULL,       -- 1 if any indexed file differs from that commit
    branch      TEXT,
    indexed_at  TEXT NOT NULL,          -- ISO 8601 UTC
    indexer     TEXT NOT NULL,          -- backend name and version, e.g. 'libclang 23.1.7'
    UNIQUE (project_id, hash)
);

CREATE TABLE IF NOT EXISTS modules (
    id         INTEGER PRIMARY KEY,
    commit_id  INTEGER NOT NULL REFERENCES commits(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    UNIQUE (commit_id, name)
);

CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY,
    commit_id   INTEGER NOT NULL REFERENCES commits(id) ON DELETE CASCADE,
    module_id   INTEGER REFERENCES modules(id) ON DELETE SET NULL,
    path        TEXT NOT NULL,          -- relative to the project root, '/' separated
    language    TEXT,
    sha256      TEXT NOT NULL,          -- of the stored text (bytes as read)
    git_blob    TEXT,                   -- git blob id of the stored text
    modified    INTEGER NOT NULL DEFAULT 0, -- 1 if the stored text differs from the commit
    line_count  INTEGER NOT NULL,
    text        TEXT NOT NULL,
    UNIQUE (commit_id, path)
);

-- Symbols that are declared or defined inside the indexed files.
-- key is the backend's stable id (clang USR, or SCIP symbol string); it survives re-indexing
-- and is what the later tables (plain_names, explainers, annotations, flowcharts) key on.
CREATE TABLE IF NOT EXISTS symbols (
    id             INTEGER PRIMARY KEY,
    commit_id      INTEGER NOT NULL REFERENCES commits(id) ON DELETE CASCADE,
    key            TEXT NOT NULL,
    name           TEXT NOT NULL,       -- short name, e.g. 'assemble'
    qualified_name TEXT NOT NULL,       -- e.g. 'cs::Problem::assemble'
    display_name   TEXT,                -- with signature where the language has one
    kind           TEXT NOT NULL,       -- namespace, class, struct, union, enum, enumerator, function,
                                        -- method, constructor, destructor, field, variable, typedef,
                                        -- type_alias, concept, macro, template ...
    parent_id      INTEGER REFERENCES symbols(id) ON DELETE SET NULL,  -- enclosing symbol
    file_id        INTEGER REFERENCES files(id) ON DELETE CASCADE,     -- definition (else first declaration)
    start_line     INTEGER, start_col INTEGER, end_line INTEGER, end_col INTEGER, -- full extent
    name_line      INTEGER, name_col INTEGER,                           -- where the name is spelled
    is_defined     INTEGER NOT NULL DEFAULT 0,
    signature      TEXT,
    documentation  TEXT,
    code_hash      TEXT,                -- sha256 of the extent text: detects when explainers go stale
    UNIQUE (commit_id, key)
);

-- Every place a symbol's name appears. role: definition, declaration, reference.
-- enclosing_id is the innermost indexed symbol whose body contains the occurrence.
CREATE TABLE IF NOT EXISTS occurrences (
    id            INTEGER PRIMARY KEY,
    commit_id     INTEGER NOT NULL REFERENCES commits(id) ON DELETE CASCADE,
    symbol_id     INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    file_id       INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    start_line    INTEGER NOT NULL, start_col INTEGER NOT NULL,
    end_line      INTEGER NOT NULL, end_col INTEGER NOT NULL,
    role          TEXT NOT NULL,
    enclosing_id  INTEGER REFERENCES symbols(id) ON DELETE SET NULL
);

-- Directed facts between symbols or files, one row per site.
-- kind: calls, uses (non-call reference from inside a symbol), inherits, overrides, includes.
-- For includes the symbol columns are NULL and src_file_id/dst_file_id are set.
CREATE TABLE IF NOT EXISTS relationships (
    id             INTEGER PRIMARY KEY,
    commit_id      INTEGER NOT NULL REFERENCES commits(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL,
    src_symbol_id  INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    dst_symbol_id  INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    src_file_id    INTEGER REFERENCES files(id) ON DELETE CASCADE,
    dst_file_id    INTEGER REFERENCES files(id) ON DELETE CASCADE,
    site_file_id   INTEGER REFERENCES files(id) ON DELETE CASCADE,
    site_line      INTEGER,
    site_col       INTEGER
);

-- The statements of each function body (libclang): kind (for, range_for, while, do, if, else,
-- switch, case, try, catch, block, return, break, continue, decl, call, assign, throw, expr), the
-- lines it spans, its parent statement (idx within the same function) and its parts as JSON (the
-- source text of the loop head, condition, returned expression, declared names, callee, ...).
CREATE TABLE IF NOT EXISTS statements (
    id          INTEGER PRIMARY KEY,
    commit_id   INTEGER NOT NULL REFERENCES commits(id) ON DELETE CASCADE,
    file_id     INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    symbol_id   INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    idx         INTEGER NOT NULL,
    start_line  INTEGER NOT NULL,
    end_line    INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    parent_idx  INTEGER,
    parts       TEXT
);
CREATE INDEX IF NOT EXISTS statements_by_symbol ON statements(commit_id, symbol_id, idx);

-- Project-specific facts from the plugin hook (see lantern/plugins.py).
CREATE TABLE IF NOT EXISTS facts (
    id          INTEGER PRIMARY KEY,
    commit_id   INTEGER NOT NULL REFERENCES commits(id) ON DELETE CASCADE,
    symbol_id   INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    file_id     INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line        INTEGER,
    kind        TEXT NOT NULL,
    value       TEXT,                   -- free text or JSON
    source      TEXT                    -- plugin name
);

-- Tables for later steps. They are keyed by symbol key and code hash, not by row id, so they
-- survive re-indexing; a row whose code_hash no longer matches the symbol is stale.

CREATE TABLE IF NOT EXISTS plain_names (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    symbol_key  TEXT NOT NULL,
    code_hash   TEXT,
    name        TEXT NOT NULL,          -- plain-language name, e.g. 'build the operator matrices'
    source      TEXT,                   -- 'human', 'plugin', or a model id
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS explainers (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    symbol_key  TEXT NOT NULL,
    code_hash   TEXT NOT NULL,
    level       TEXT NOT NULL DEFAULT 'summary', -- summary, detail, ...
    body        TEXT NOT NULL,          -- markdown
    source      TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (project_id, symbol_key, code_hash, level)
);

CREATE TABLE IF NOT EXISTS annotations (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    symbol_key  TEXT,                   -- anchor to a symbol, or
    file_path   TEXT,                   -- to a file range
    start_line  INTEGER, end_line INTEGER,
    anchor_hash TEXT,                   -- sha256 of the anchored text when written
    commit_hash TEXT,                   -- commit the note was written against
    style       TEXT NOT NULL DEFAULT 'margin',  -- margin, note (collapsible)
    body        TEXT NOT NULL,
    author      TEXT,
    stale       INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flowcharts (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    symbol_key  TEXT NOT NULL,
    code_hash   TEXT NOT NULL,
    mermaid     TEXT NOT NULL,          -- Mermaid source; node ids anchor to line ranges
    anchors     TEXT,                   -- JSON: node id -> {file, start_line, end_line}
    stale       INTEGER NOT NULL DEFAULT 0,
    source      TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_files_commit        ON files(commit_id, path);
CREATE INDEX IF NOT EXISTS ix_symbols_name        ON symbols(commit_id, name);
CREATE INDEX IF NOT EXISTS ix_symbols_qname       ON symbols(commit_id, qualified_name);
CREATE INDEX IF NOT EXISTS ix_symbols_file        ON symbols(file_id);
CREATE INDEX IF NOT EXISTS ix_symbols_parent      ON symbols(parent_id);
CREATE INDEX IF NOT EXISTS ix_occ_symbol          ON occurrences(symbol_id);
CREATE INDEX IF NOT EXISTS ix_occ_file            ON occurrences(file_id, start_line);
CREATE INDEX IF NOT EXISTS ix_rel_src             ON relationships(src_symbol_id, kind);
CREATE INDEX IF NOT EXISTS ix_rel_dst             ON relationships(dst_symbol_id, kind);
CREATE INDEX IF NOT EXISTS ix_rel_commit          ON relationships(commit_id, kind);
CREATE INDEX IF NOT EXISTS ix_facts_symbol        ON facts(symbol_id);
CREATE INDEX IF NOT EXISTS ix_annotations_anchor  ON annotations(project_id, symbol_key);
