-- task 0077 (P1 foundation), owner A9 (0088): trackers (the design notes). Additive
-- only; empty until A9 ships. `person` and `scope` on the child tables too (P1 rule), equal to the
-- parent tracker's.

CREATE TABLE tracker (
    tracker_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'generic',      -- vacation | project | health | purchase | school | generic
    brief TEXT NOT NULL,                       -- his words: what to track and why (<= 2000)
    sources TEXT NOT NULL,                     -- JSON (design 5.2)
    hints TEXT NOT NULL DEFAULT '[]',          -- JSON list of learned include/exclude hints
    note TEXT NOT NULL DEFAULT '',             -- the living note (<= 4000 chars)
    note_trust TEXT NOT NULL DEFAULT 'T2',     -- T3 if any T3 entry fed it (then fenced in briefs)
    nudges TEXT NOT NULL DEFAULT '{}',         -- JSON: e.g. {"before_days": [30, 7, 1]}
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','archived')),
    job_id INTEGER REFERENCES job (job_id),    -- its refresh job
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_refreshed_at TEXT
);
CREATE INDEX tracker_person ON tracker (person, scope, status);

CREATE TABLE tracker_entry (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tracker_id INTEGER NOT NULL REFERENCES tracker (tracker_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    source TEXT NOT NULL,                      -- calendar | mail | reminders | drive | web | manual
    external_id TEXT NOT NULL,                 -- event id + occurrence start, Message-ID, path
    group_key TEXT,                            -- entries of one trip / one episode share it
    title TEXT NOT NULL,
    start TEXT,
    end TEXT,
    data TEXT NOT NULL DEFAULT '{}',
    content_sha256 TEXT NOT NULL,              -- refresh compares this (no model if unchanged)
    verdict TEXT NOT NULL CHECK (verdict IN ('in','out','unsure')),
    verdict_by TEXT NOT NULL CHECK (verdict_by IN ('hint','model','owner')),
    confidence REAL NOT NULL DEFAULT 1.0,
    ask_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tracker_id, source, external_id)
);

CREATE TABLE tracker_event (                   -- history: refreshed, note changed, asked, nudged
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tracker_id INTEGER NOT NULL REFERENCES tracker (tracker_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX tracker_event_tracker ON tracker_event (tracker_id, event_id);
