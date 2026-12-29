-- task 0120 (S1b): what the school brief put into the family calendar. Additive: one new table,
-- nothing else changes, so code at 05ada84 (schema 48) runs unchanged on a schema-49 database.
-- One row per (person, scope, record_key); record_key = sha256 of (person, scope, child, source
-- citation "<issue url>#<cite>|<item key>"), also the harbor action key of the event
-- (harbor://action/<record_key>), so a rerun never adds twice and [Undo] removes only these.
-- state: added (written by S1b), existing (already in the family calendar: skipped), removed
-- (taken out by [Undo]). Titles come from T3 text (cleaned, no links); shown capped.

CREATE TABLE school_calendar_event (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    child_id INTEGER NOT NULL REFERENCES child_profile (child_id),
    record_key TEXT NOT NULL CHECK (length(record_key) = 64),
    source_ref TEXT NOT NULL,
    issue_id INTEGER REFERENCES school_issue (issue_id),
    brief_id INTEGER REFERENCES school_brief (brief_id),
    tracker_item_id INTEGER,
    item_key TEXT,
    cite TEXT,
    title TEXT NOT NULL,
    event_date TEXT NOT NULL,                  -- YYYY-MM-DD (local)
    start_at TEXT,
    end_at TEXT,
    all_day INTEGER NOT NULL DEFAULT 1 CHECK (all_day IN (0, 1)),
    prep INTEGER NOT NULL DEFAULT 0 CHECK (prep IN (0, 1)),
    alarms TEXT NOT NULL DEFAULT '[]',         -- JSON list of minutes before the start
    external_id TEXT,                          -- EventKit id from harbor-mac
    existing_title TEXT,                       -- state 'existing': the event that was already there
    state TEXT NOT NULL CHECK (state IN ('added','existing','removed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (person, scope, record_key)
);
CREATE INDEX school_calendar_event_child ON school_calendar_event (child_id, event_date);
CREATE INDEX school_calendar_event_brief ON school_calendar_event (brief_id);
