-- files.sqlite 0001 (W5, 2026-10-27): harbor-files core catalog (the design notes).
-- files.sqlite has its own numbering: W5 owns 0001, then W9, W10, W18. Additive only afterwards.
-- No `rule` table here: filing rules live in agent.sqlite, one `rule` table with a `domain`
-- column (NIGHT_PLAN Q5, W22). The core reads them through agent_harbor.files.rules.RuleLookup.

-- Registered callers (bots). The token itself is never stored: only its Keychain item name.
CREATE TABLE caller (
    name            TEXT PRIMARY KEY CHECK (name GLOB '[a-z]*' AND length(name) <= 40),
    token_keychain  TEXT NOT NULL,
    allowed_scopes  TEXT NOT NULL,           -- JSON array of scope patterns ("personal", "project:*")
    default_scope   TEXT NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- Taxonomy. The pipeline never creates a top-level category by itself (FP section 7).
CREATE TABLE category (
    category_id          INTEGER PRIMARY KEY,
    path                 TEXT NOT NULL UNIQUE,
    parent_id            INTEGER REFERENCES category(category_id),
    level                INTEGER NOT NULL CHECK (level >= 1),
    label_en             TEXT NOT NULL,
    label_es             TEXT NOT NULL,
    default_sensitivity  TEXT NOT NULL DEFAULT 'normal' CHECK (default_sensitivity IN ('normal', 'sensitive')),
    created_by           TEXT NOT NULL,
    approved_by          TEXT,
    approved_at          TEXT
);

-- FP decision 2: the 12 top-level categories (English folder names, Spanish labels as aliases).
-- identity and health are sensitive by default (FP decision 6).
INSERT INTO category (path, parent_id, level, label_en, label_es, default_sensitivity, created_by, approved_by, approved_at) VALUES
    ('identity', NULL, 1, 'Identity', 'identidad', 'sensitive', 'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('health',   NULL, 1, 'Health',   'salud',     'sensitive', 'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('finance',  NULL, 1, 'Finance',  'finanzas',  'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('home',     NULL, 1, 'Home',     'hogar',     'normal',     'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('family',   NULL, 1, 'Family',   'familia',   'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('work',     NULL, 1, 'Work',     'trabajo',   'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('travel',   NULL, 1, 'Travel',   'viajes',    'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('learning', NULL, 1, 'Learning', 'aprendizaje','normal',   'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('projects', NULL, 1, 'Projects', 'proyectos', 'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('media',    NULL, 1, 'Media',    'medios',    'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('notes',    NULL, 1, 'Notes',    'notas',     'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z'),
    ('other',    NULL, 1, 'Other',    'otros',     'normal',    'migration', 'owner', '2026-10-27T00:00:00.000000Z');

-- One row per distinct file per scope (sha256 unique per scope). A second arrival of the same
-- bytes in the same scope adds a file_source row only (FP section 4 step 3).
CREATE TABLE file (
    file_id         INTEGER PRIMARY KEY,
    scope           TEXT NOT NULL,
    sha256          TEXT NOT NULL CHECK (length(sha256) = 64),
    size            INTEGER NOT NULL CHECK (size >= 0),
    mime            TEXT,
    detected_type   TEXT,
    ext             TEXT NOT NULL DEFAULT '',
    type_mismatch   INTEGER NOT NULL DEFAULT 0 CHECK (type_mismatch IN (0, 1)),
    original_name   TEXT NOT NULL,
    safe_name       TEXT NOT NULL,
    title           TEXT,
    summary         TEXT,
    doc_date        TEXT,
    language        TEXT,
    category_id     INTEGER REFERENCES category(category_id),
    subfolder       TEXT,
    staging_path    TEXT,                  -- caller payload on the internal disk until landed
    inbox_path      TEXT,                  -- relative to the HomeData mount
    final_path      TEXT,                  -- relative to the HomeData mount
    status          TEXT NOT NULL CHECK (status IN ('received', 'landed', 'processing', 'proposed',
                        'awaiting_confirm', 'filing', 'filed', 'duplicate', 'rejected', 'failed')),
    sensitivity     TEXT NOT NULL DEFAULT 'normal' CHECK (sensitivity IN ('normal', 'sensitive')),
    encrypted       INTEGER NOT NULL DEFAULT 0 CHECK (encrypted IN (0, 1)),
    confidence      REAL,
    classified_by   TEXT,                  -- rule:<id> | model | human
    duration_s      REAL,
    pages           INTEGER,
    width           INTEGER,
    height          INTEGER,
    exif_taken_at   TEXT,
    gps_lat         REAL,
    gps_lon         REAL,
    last_error      TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    received_at     TEXT NOT NULL,
    landed_at       TEXT,
    filed_at        TEXT,
    updated_at      TEXT NOT NULL,
    UNIQUE (scope, sha256)
);
CREATE INDEX file_status ON file(status, updated_at);
CREATE INDEX file_scope_filed ON file(scope, filed_at);

-- One row per arrival (duplicates keep their provenance). (caller, handoff_id) makes the spool
-- and the API idempotent: the same hand-off processed twice (crash, restart) is one arrival.
CREATE TABLE file_source (
    source_id     INTEGER PRIMARY KEY,
    file_id       INTEGER NOT NULL REFERENCES file(file_id),
    caller        TEXT NOT NULL REFERENCES caller(name),
    handoff_id    TEXT NOT NULL,
    channel       TEXT,
    bot           TEXT,
    chat_id       TEXT,
    topic_id      TEXT,
    message_id    TEXT,
    sender_id     TEXT,
    caption       TEXT,
    intent        TEXT NOT NULL DEFAULT 'archive' CHECK (intent IN ('archive', 'instruction')),
    original_name TEXT,
    is_duplicate  INTEGER NOT NULL DEFAULT 0 CHECK (is_duplicate IN (0, 1)),
    received_at   TEXT NOT NULL,
    UNIQUE (caller, handoff_id)
);
CREATE INDEX file_source_file ON file_source(file_id);

-- Derived outputs (lanes, W9+). Each records its processor so a file can be reprocessed.
CREATE TABLE derived (
    derived_id        INTEGER PRIMARY KEY,
    file_id           INTEGER NOT NULL REFERENCES file(file_id),
    kind              TEXT NOT NULL CHECK (kind IN ('text', 'transcript_json', 'transcript_txt', 'summary',
                          'caption', 'schema', 'keyframe', 'meta')),
    path              TEXT,
    inline            TEXT,
    sha256            TEXT,
    processor         TEXT NOT NULL,
    processor_version TEXT NOT NULL,
    params_hash       TEXT,
    created_at        TEXT NOT NULL,
    superseded_by     INTEGER REFERENCES derived(derived_id)
);
CREATE INDEX derived_file ON derived(file_id);

-- Full text per file; never stored for sensitive files (FP decision 5).
CREATE TABLE file_text (
    file_id  INTEGER NOT NULL REFERENCES file(file_id),
    kind     TEXT NOT NULL,
    content  TEXT NOT NULL,
    PRIMARY KEY (file_id, kind)
);

-- FTS5, rowid = file_id. unicode61 remove_diacritics 2: `facturacion` finds `Facturación`.
CREATE VIRTUAL TABLE file_fts USING fts5(
    title, summary, body, tags, people, original_name,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE entity (
    entity_id   INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES file(file_id),
    kind        TEXT NOT NULL CHECK (kind IN ('person', 'org', 'date', 'amount', 'place', 'action_item')),
    value       TEXT NOT NULL,
    normalized  TEXT,
    at_s        REAL
);
CREATE INDEX entity_file ON entity(file_id);

CREATE TABLE tag (
    tag_id    INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE,
    alias_es  TEXT
);

CREATE TABLE file_tag (
    file_id  INTEGER NOT NULL REFERENCES file(file_id),
    tag_id   INTEGER NOT NULL REFERENCES tag(tag_id),
    source   TEXT NOT NULL CHECK (source IN ('rule', 'model', 'human')),
    PRIMARY KEY (file_id, tag_id)
);

-- Audit trail of proposals and decisions (also the data for FP decision 8's accuracy number).
CREATE TABLE decision (
    decision_id  INTEGER PRIMARY KEY,
    file_id      INTEGER NOT NULL REFERENCES file(file_id),
    proposed     TEXT,                    -- JSON
    final        TEXT,                    -- JSON
    action       TEXT NOT NULL CHECK (action IN ('propose', 'accept', 'change', 'reject', 'later')),
    decided_by   TEXT NOT NULL,           -- human:<caller> | rule:<id> | auto | model
    decided_at   TEXT NOT NULL
);
CREATE INDEX decision_file ON decision(file_id);

-- Steps of the state machine (land, file, lanes later): attempts and last error per stage.
CREATE TABLE job (
    job_id       INTEGER PRIMARY KEY,
    file_id      INTEGER NOT NULL REFERENCES file(file_id),
    stage        TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('running', 'done', 'failed', 'waiting')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    error        TEXT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    UNIQUE (file_id, stage)
);
