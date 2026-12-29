-- 2026-10-27 night 1, W8 (task 0040): personal agent engine core (the design notes).
-- Additive only. Ships dark: no rows are created by this migration; the scheduler in the
-- coordinator (agent_harbor.engine) finds no jobs and does nothing.
--
-- Every table carries caller (the bot instance that created the row, e.g. 'shelly'), scope (whose
-- data, e.g. 'personal:owner'; later 'family:shared') and owner (the person, e.g. 'owner'),
-- so the family phase reuses the same schema in family.sqlite (PA 2.7, decision 14).
-- matter_id columns have no foreign key: the matter table comes in W13 (migration 0018).

-- A job: a watcher, a scheduled run, a reminder or a matter wake-up (PA 1.3).
CREATE TABLE job (
    job_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    creator TEXT NOT NULL,                   -- 'owner' or the agent that created it ('shelly')
    kind TEXT NOT NULL CHECK (kind IN ('watch', 'run', 'remind', 'wake')),
    title TEXT NOT NULL,
    schedule TEXT NOT NULL,                  -- 'at <iso>' | 'every <n><s|m|h|d>' | 'cron <5 fields>'
    tz TEXT NOT NULL,                        -- IANA zone the schedule is read in
    anchor_at TEXT NOT NULL,                 -- 'every' slots are anchor_at + k * interval
    offset_s INTEGER NOT NULL DEFAULT 0 CHECK (offset_s BETWEEN 0 AND 240),  -- fixed spread, 0-4 min
    catch_up TEXT NOT NULL DEFAULT 'once' CHECK (catch_up IN ('once', 'skip')),
    grace_s INTEGER,                         -- 'once' catches a missed slot only this late; NULL = always
    brief TEXT NOT NULL DEFAULT '',
    config TEXT NOT NULL DEFAULT '{}',       -- JSON: watch source settings, budget, ...
    matter_id INTEGER,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'paused', 'failing', 'cancelled', 'done')),
    next_slot TEXT,                          -- nominal time of the next run (the uniqueness key)
    next_run_at TEXT,                        -- next_slot + offset_s: when the scheduler fires it
    last_slot TEXT,
    last_run_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- the idle tick is one lookup on this index
CREATE INDEX job_due ON job (status, next_run_at);
CREATE INDEX job_scope ON job (scope, status);

-- One firing of a job. UNIQUE (job_id, slot): a restart can never fire the same slot twice.
CREATE TABLE job_run (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES job (job_id),
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    slot TEXT NOT NULL,
    state TEXT NOT NULL
        CHECK (state IN ('dispatched', 'ok', 'failed', 'skipped')),
    late INTEGER NOT NULL DEFAULT 0,         -- 1: fired as a catch-up after the slot was missed
    task_id INTEGER,                         -- the task created for it, if any
    error TEXT,
    fired_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (job_id, slot)
);
CREATE INDEX job_run_state ON job_run (state);

-- Per watch job: where the probe stopped (PA 2.2).
CREATE TABLE watch_cursor (
    job_id INTEGER PRIMARY KEY REFERENCES job (job_id),
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    source TEXT NOT NULL,
    mail_rowid INTEGER,                      -- Mail's Envelope Index row id
    store_file_id TEXT,                      -- identity of Mail's store file (rebuild detection)
    page_hash TEXT,
    snapshot_path TEXT,
    updated_at TEXT NOT NULL
);

-- Every new item seen by a watcher, once: triaged once (PA 1.1, 2.3).
CREATE TABLE seen_item (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    source TEXT NOT NULL,                    -- e.g. 'mail:<account id>', 'web:<job id>'
    external_id TEXT NOT NULL,               -- for email the Message-ID header, not Mail's row id
    job_id INTEGER REFERENCES job (job_id),
    state TEXT NOT NULL DEFAULT 'new',
    first_seen_at TEXT NOT NULL,
    UNIQUE (source, external_id)
);

-- A message at a time, sent by the coordinator (no worker, no model). Late under 12 h: sent with
-- "(late)"; later than that: folded into the next digest (PA 2.3).
CREATE TABLE reminder (
    reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    matter_id INTEGER,
    text TEXT NOT NULL,
    due_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'sent', 'folded', 'cancelled')),
    late INTEGER NOT NULL DEFAULT 0,
    delivered_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX reminder_due ON reminder (state, due_at);

-- One row per proposed action: origin, type, payload, decision, state, external id (PA 2.2, 2.3).
CREATE TABLE engine_action (
    action_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    origin TEXT NOT NULL,                    -- triage | owner | shelly | job:<id> ...
    type TEXT NOT NULL,
    payload TEXT NOT NULL,                   -- JSON
    payload_hash TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,    -- hash of type + target + payload
    decision TEXT,                           -- silent | tell | ask | reject
    state TEXT NOT NULL DEFAULT 'proposed'
        CHECK (state IN ('proposed', 'approved', 'started', 'done', 'failed', 'outcome_unknown',
                         'rejected')),
    external_id TEXT,
    result TEXT,
    job_run_id INTEGER REFERENCES job_run (run_id),
    seen_item_id INTEGER REFERENCES seen_item (item_id),
    matter_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX engine_action_state ON engine_action (state);
