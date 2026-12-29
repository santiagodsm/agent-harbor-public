-- task 0077 (P1 foundation), owner A8 (0084): calendar understanding (the design notes
-- 6.7). Columns designed by P1 from 6.7: one class per event occurrence, and periods (a run of
-- related events: a vacation, a trip). Additive only; empty until A8 ships.

-- A period: consecutive related events as one thing ("Vacation Dec 12-18 (Merida)").
CREATE TABLE calendar_period (
    period_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('vacation','travel','work','family','kids_school',
        'appointment','birthday','holiday','other')),
    title TEXT NOT NULL,                       -- one line, Shelly's words
    start TEXT NOT NULL,                       -- ISO date or date-time (local)
    end TEXT NOT NULL,
    place TEXT NOT NULL DEFAULT '',
    source_refs TEXT NOT NULL DEFAULT '[]',    -- JSON list: {"source": "calendar"|"mail"|..., "ref": ...}
    confidence REAL NOT NULL DEFAULT 1.0,      -- 0..1
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','dismissed','superseded')),
    created_by TEXT NOT NULL,                  -- 'job:<n>' | '<agent>' | 'telegram:<id>'
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX calendar_period_person ON calendar_period (person, scope, start);

-- The class of one event occurrence (a recurring event has one row per occurrence start).
CREATE TABLE calendar_class (
    class_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    event_id TEXT NOT NULL,                    -- EventKit eventIdentifier
    occurrence_start TEXT NOT NULL,            -- ISO start of this occurrence
    calendar_id TEXT NOT NULL DEFAULT '',      -- EventKit calendarIdentifier (data_map.external_id)
    category TEXT NOT NULL CHECK (category IN ('vacation','travel','work','family','kids_school',
        'appointment','birthday','holiday','other')),
    period_id INTEGER REFERENCES calendar_period (period_id),
    confidence REAL NOT NULL DEFAULT 1.0,      -- 0..1
    verdict_by TEXT NOT NULL CHECK (verdict_by IN ('hint','model','owner')),
    content_sha256 TEXT NOT NULL DEFAULT '',   -- title/time/location hash: unchanged = no model run
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (person, event_id, occurrence_start)
);
CREATE INDEX calendar_class_period ON calendar_class (period_id);
