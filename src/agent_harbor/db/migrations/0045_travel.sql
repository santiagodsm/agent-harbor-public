-- task 0099 (N0 foundation), owner S2 (0113): flights and reservations from mail and calendar,
-- the flight status monitor and fare watches (handoff 2026-10-29 section 5 item 5 S2). Additive;
-- empty until S2 ships. Times are ISO 8601 with their offset plus the IANA zone. Confirmation
-- codes are stored here only: never in Pushover, logs, audit metadata or signal titles.
-- Besides the three tables of section 7 this file holds S2's fare watches, their price history
-- and the mail scan cursor (same package; no other file owns them).

CREATE TABLE trip (
    trip_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    title TEXT NOT NULL,
    destination TEXT,                          -- city / place label
    destination_lat REAL,
    destination_lon REAL,
    start_at TEXT,
    end_at TEXT,
    tz TEXT,
    status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned','active','done','cancelled')),
    calendar_ref TEXT,                         -- matching calendar event, if any
    calendar_proposed_at TEXT,                 -- the approval card for a missing event
    source_refs TEXT NOT NULL DEFAULT '[]',    -- JSON: Message-IDs, event ids
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX trip_scope ON trip (person, scope, start_at);

CREATE TABLE trip_segment (
    segment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id INTEGER REFERENCES trip (trip_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'flight' CHECK (kind IN ('flight','train','bus','ferry','car','other')),
    carrier TEXT,                              -- airline name / IATA code
    number TEXT,                               -- flight number 'UA 1234'
    origin TEXT,                               -- IATA or place
    destination TEXT,
    depart_at TEXT,
    depart_tz TEXT,
    arrive_at TEXT,
    arrive_tz TEXT,
    confirmation_code TEXT,                    -- sensitive (see header)
    passengers TEXT NOT NULL DEFAULT '[]',     -- JSON names
    seat TEXT,
    status TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled','changed','delayed',
        'cancelled','departed','arrived')),
    status_detail TEXT NOT NULL DEFAULT '{}',  -- JSON: gate, terminal, delay minutes, source
    checkin_opens_at TEXT,                     -- default depart_at - travel.checkin_hours
    checkin_nudged_at TEXT,
    last_status_check_at TEXT,
    external_key TEXT,                         -- dedupe: carrier + number + local depart date
    source_refs TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX trip_segment_key ON trip_segment (person, scope, external_key) WHERE external_key IS NOT NULL;
CREATE INDEX trip_segment_depart ON trip_segment (person, scope, depart_at);

CREATE TABLE reservation (
    reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id INTEGER REFERENCES trip (trip_id),
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('hotel','car','restaurant','activity','other')),
    name TEXT NOT NULL,                        -- place / provider
    address TEXT,
    lat REAL,
    lon REAL,
    start_at TEXT,
    end_at TEXT,
    tz TEXT,
    party_size INTEGER,
    confirmation_code TEXT,                    -- sensitive (see header)
    cancellation_terms TEXT,                   -- when stated
    status TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked','changed','cancelled')),
    external_key TEXT,
    source_refs TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX reservation_key ON reservation (person, scope, external_key) WHERE external_key IS NOT NULL;
CREATE INDEX reservation_start ON reservation (person, scope, start_at);

-- "watch JFK to LIS Mar 3-9, alert under USD 400": checked once a day through the browser tool on
-- a public fare search; never books or pays.
CREATE TABLE fare_watch (
    watch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    depart_from TEXT NOT NULL,                 -- date range of the outbound
    depart_to TEXT,
    return_from TEXT,
    return_to TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    target_price REAL,
    drop_pct REAL NOT NULL DEFAULT 10,         -- alert on a drop of this much or more
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','cancelled','expired')),
    last_price REAL,
    last_checked_at TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX fare_watch_scope ON fare_watch (person, scope, status);

CREATE TABLE fare_price (
    price_id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER NOT NULL REFERENCES fare_watch (watch_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    price REAL,
    currency TEXT NOT NULL DEFAULT 'USD',
    source_host TEXT,                          -- host of the public search page only
    detail TEXT NOT NULL DEFAULT '{}',         -- JSON: carrier, stops, dates found
    observed_at TEXT NOT NULL
);
CREATE INDEX fare_price_watch ON fare_price (watch_id, observed_at);

-- Mail backfill (12 months) then a cursor, per account.
CREATE TABLE travel_cursor (
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    account TEXT NOT NULL,
    backfill_from TEXT,
    backfill_done_at TEXT,
    last_received_at TEXT,
    last_rowid INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (person, scope, account)
);
