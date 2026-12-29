-- task 0077 (P1 foundation), owner A3 (0080): standing instructions, the plain-language layer every
-- session reads (the design notes). Additive only; empty until A3 ships.

CREATE TABLE instruction (
    instruction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    domain TEXT NOT NULL CHECK (domain IN ('general','mail','calendar','reminders','files',
        'chat','attention','trackers','web','alerts')),
    text TEXT NOT NULL,                        -- one plain line, <= 300 chars
    applies_to TEXT NOT NULL DEFAULT '["chat","act","run","triage"]',  -- session kinds (design 4.2)
    rule_id INTEGER REFERENCES rule (rule_id), -- set when a deterministic part was compiled
    version INTEGER NOT NULL DEFAULT 1,
    parent_id INTEGER REFERENCES instruction (instruction_id),  -- previous version
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','active','paused','removed','rejected','superseded')),
    source TEXT NOT NULL CHECK (source IN ('chat','correction','feedback','review','command','migrated')),
    payload_sha256 TEXT NOT NULL,              -- what the Approve button is bound to
    hits INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    removed_at TEXT
);
CREATE INDEX instruction_active ON instruction (person, scope, status, domain);
