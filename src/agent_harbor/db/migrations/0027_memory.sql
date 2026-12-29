-- task 0077 (P1 foundation), owner A1 (0078): Shelly's memory of the owner (the design notes
-- 2.1). Additive only: new tables, nothing writes to them until A1 ships (switch and ops off).
-- Per person and scope (FAMILY_PHASE): `person` is the lookup key, `scope` says who may see a row.
-- Frozen once round 1 is cut: a later column comes in a new migration from 0035 on.

CREATE TABLE memory_item (
    memory_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,                      -- profile_person.person
    scope TEXT NOT NULL,                       -- 'personal:<person>' | 'family:shared' | ...
    kind TEXT NOT NULL CHECK (kind IN ('person','place','preference','routine','fact','topic','vocabulary')),
    subject TEXT NOT NULL,                     -- short key: 'Andy', 'dentist', 'vacation'
    aliases TEXT NOT NULL DEFAULT '[]',        -- JSON list of other names for the subject
    text TEXT NOT NULL,                        -- one line, <= 300 chars (profile.check_line rules)
    data TEXT NOT NULL DEFAULT '{}',           -- JSON, small structured part
    trust TEXT NOT NULL CHECK (trust IN ('stated','observed','inferred','external','confirmed')),
    source_kind TEXT NOT NULL,                 -- chat | correction | extraction | triage | calendar
                                               -- | reminders | sent_mail | profile | tracker | review
    source_ref TEXT NOT NULL DEFAULT '',       -- message id, task id, seen_item id, event id
    confidence REAL NOT NULL DEFAULT 1.0,      -- 0..1
    importance INTEGER NOT NULL DEFAULT 1,     -- 0 low, 1 normal, 2 core (always in the brief)
    sensitivity TEXT NOT NULL DEFAULT 'normal' CHECK (sensitivity IN ('normal','private','sensitive')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('pending','active','superseded','expired','forgotten')),
    supersedes_id INTEGER REFERENCES memory_item (memory_id),
    expires_at TEXT,
    last_confirmed_at TEXT,
    last_used_at TEXT,                         -- from lease provenance, never from model claims
    use_count INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,                  -- 'telegram:<id>' | '<agent>' | 'job:<n>'
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX memory_person ON memory_item (person, scope, status, kind);

-- Full-text index over subject, aliases and text; an external-content table kept in sync by the
-- three triggers below (a forgotten row has its text blanked by an UPDATE, which re-indexes it).
CREATE VIRTUAL TABLE memory_fts USING fts5 (subject, aliases, text, content='memory_item',
    content_rowid='memory_id');

CREATE TRIGGER memory_fts_ai AFTER INSERT ON memory_item BEGIN
    INSERT INTO memory_fts (rowid, subject, aliases, text)
    VALUES (new.memory_id, new.subject, new.aliases, new.text);
END;
CREATE TRIGGER memory_fts_ad AFTER DELETE ON memory_item BEGIN
    INSERT INTO memory_fts (memory_fts, rowid, subject, aliases, text)
    VALUES ('delete', old.memory_id, old.subject, old.aliases, old.text);
END;
CREATE TRIGGER memory_fts_au AFTER UPDATE OF subject, aliases, text ON memory_item BEGIN
    INSERT INTO memory_fts (memory_fts, rowid, subject, aliases, text)
    VALUES ('delete', old.memory_id, old.subject, old.aliases, old.text);
    INSERT INTO memory_fts (rowid, subject, aliases, text)
    VALUES (new.memory_id, new.subject, new.aliases, new.text);
END;

-- Append-only history. Hashes only: a forgotten text is never kept here.
CREATE TABLE memory_event (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL REFERENCES memory_item (memory_id),
    person TEXT NOT NULL,                      -- = memory_item.person (P1 rule: person + scope on every table)
    scope TEXT NOT NULL,                       -- = memory_item.scope at the time of the event
    op TEXT NOT NULL CHECK (op IN ('create','confirm','edit','supersede','expire','forget','restore','activate','reject')),
    before_sha256 TEXT,
    after_sha256 TEXT,
    actor TEXT NOT NULL,
    origin TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX memory_event_item ON memory_event (memory_id, event_id);
