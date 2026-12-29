-- 2026-10-27 (task 0015): selfheal -> Telegram incidents. One row per incident; repeats of the
-- same open incident are deduped into it (count, last_seen) instead of new messages.
-- (Merge note: if another branch also adds 0010, renumber this file to the next free number.)

CREATE TABLE incident (
    incident_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,                    -- who reported the first event: selfheal | harbor
    service TEXT NOT NULL,                   -- selfheal service name (mediaapp, harbor_worker, ...)
    dedupe_key TEXT NOT NULL,                -- events with the same key join the active incident
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),  -- highest seen
    status TEXT NOT NULL CHECK (status IN ('open', 'muted', 'resolved')),
    kind TEXT NOT NULL,                      -- last event kind: alert|repairing|unfixed|fixed|restarted|offline
    title TEXT NOT NULL,                     -- latest event
    message TEXT NOT NULL,
    context TEXT NOT NULL,                   -- JSON: the latest event as received (check, fix, log tail, ...)
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    mute_until TEXT,
    resolved_at TEXT,
    resolved_by TEXT,
    -- Telegram: the summary message lives in the Selfheal topic (outbound row -> message id)
    chat_id INTEGER,
    message_thread_id INTEGER,
    outbound_id INTEGER,
    own_thread_id INTEGER,                   -- dedicated topic ("Open thread"), if any
    notify_state TEXT NOT NULL DEFAULT 'post' CHECK (notify_state IN ('post', 'edit', 'none')),
    followup TEXT,                           -- short notice still to post (status change, escalation)
    pushover_at TEXT,                        -- Pushover fallback sent (or attempted) at
    pushover_result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- at most one active (open or muted) incident per key
CREATE UNIQUE INDEX incident_active_key ON incident (dedupe_key) WHERE status IN ('open', 'muted');
CREATE INDEX incident_notify ON incident (notify_state);

-- Every event received (spool file or internal source), once: the spool file id is the key, so a
-- file re-read after a crash (before it was moved to done/) is not counted twice.
CREATE TABLE incident_event (
    event_key TEXT PRIMARY KEY,
    incident_id INTEGER NOT NULL REFERENCES incident (incident_id),
    source TEXT NOT NULL,
    severity TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    event_time TEXT,
    received_at TEXT NOT NULL
);
CREATE INDEX incident_event_incident ON incident_event (incident_id);
