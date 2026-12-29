-- task 0077 (P1 foundation), owner A2b (0082): the map of his lists and calendars
-- (the design notes). Additive only; empty until A2b ships.

CREATE TABLE data_map (
    map_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('reminders','calendar')),
    external_id TEXT NOT NULL,                 -- EventKit calendarIdentifier
    name TEXT NOT NULL,                        -- 'Super', 'Recordatorios', 'Home', 'Birthdays'
    account TEXT NOT NULL,                     -- 'iCloud', 'Google', 'Subscribed'
    category TEXT NOT NULL,                    -- grocery | shopping | todo | work | family | kids_school
                                               -- | travel | health | appointments | birthdays | holidays | other
    purpose TEXT NOT NULL,                     -- one line
    keywords TEXT NOT NULL DEFAULT '[]',       -- JSON list, learned from its items
    shared TEXT NOT NULL DEFAULT 'unknown' CHECK (shared IN ('no','yes','unknown')),
    writable TEXT NOT NULL DEFAULT 'no' CHECK (writable IN ('no','create')),
    role TEXT,                                 -- helper role slug when writable ('super')
    item_count INTEGER,
    last_scanned_at TEXT,
    confirmed_by TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (person, source, external_id)
);
CREATE INDEX data_map_person ON data_map (person, scope, source);
