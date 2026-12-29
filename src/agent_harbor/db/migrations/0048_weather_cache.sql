-- task 0099 (N0 foundation), owner W1 (0121): the weather cache and its call log (handoff
-- 2026-10-29 section 5 item 7). Additive; empty until W1 ships. TTLs: forecasts 30 min, alerts
-- 5 min, geocoding 30 days. `body` is the API's JSON: its text (alert headlines, descriptions) is
-- T3, fenced and capped wherever it is shown. weather_call is the rate limit's ledger (at most 60
-- calls an hour across both sources).

CREATE TABLE weather_cache (
    cache_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('open_meteo','nws','geocode')),
    kind TEXT NOT NULL CHECK (kind IN ('now','forecast','alerts','geocode')),
    key TEXT NOT NULL,                         -- normalised request ('39.74,-104.99|forecast|3')
    location TEXT,                             -- label ('home', 'Mexico City')
    lat REAL,
    lon REAL,
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status_code INTEGER,
    body TEXT NOT NULL,                        -- JSON
    UNIQUE (person, scope, source, key)
);
CREATE INDEX weather_cache_expires ON weather_cache (expires_at);

CREATE TABLE weather_call (
    call_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('open_meteo','nws','geocode')),
    status_code INTEGER,
    ok INTEGER NOT NULL DEFAULT 0 CHECK (ok IN (0, 1)),
    called_at TEXT NOT NULL
);
CREATE INDEX weather_call_at ON weather_call (called_at);
