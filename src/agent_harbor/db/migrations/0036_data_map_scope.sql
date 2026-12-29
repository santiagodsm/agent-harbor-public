-- task 0099 (N0 foundation), owner L2 (0116): data_map's unique key gains the scope
-- (handoff 2026-10-29 section 7; review round 1 finding 16 of the awareness night: a row of one
-- scope blocked the same list in another scope). The key was an inline UNIQUE constraint (0030),
-- which SQLite cannot drop, so this is a table rebuild (the 0034 precedent): every row is copied
-- with an explicit column list (never SELECT *), the columns are unchanged, so the old code
-- (05ada84) still inserts its rows. New key: UNIQUE (person, scope, source, external_id).

CREATE TABLE data_map_new (
    map_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('reminders','calendar')),
    external_id TEXT NOT NULL,                 -- EventKit calendarIdentifier
    name TEXT NOT NULL,
    account TEXT NOT NULL,
    category TEXT NOT NULL,
    purpose TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '[]',
    shared TEXT NOT NULL DEFAULT 'unknown' CHECK (shared IN ('no','yes','unknown')),
    writable TEXT NOT NULL DEFAULT 'no' CHECK (writable IN ('no','create')),
    role TEXT,
    item_count INTEGER,
    last_scanned_at TEXT,
    confirmed_by TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (person, scope, source, external_id)
);
INSERT INTO data_map_new (map_id, person, scope, source, external_id, name, account, category, purpose,
                          keywords, shared, writable, role, item_count, last_scanned_at, confirmed_by,
                          updated_at)
SELECT map_id, person, scope, source, external_id, name, account, category, purpose, keywords, shared,
       writable, role, item_count, last_scanned_at, confirmed_by, updated_at
FROM data_map;
DROP TABLE data_map;
ALTER TABLE data_map_new RENAME TO data_map;
CREATE INDEX data_map_person ON data_map (person, scope, source);
