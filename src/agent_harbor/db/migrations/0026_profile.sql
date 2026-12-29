-- task 0070: a per-person profile (how the person writes and what they prefer) that Shelly loads in
-- every chat/act session and in mail triage reply drafts (the design notes).
-- Additive, plus one table rebuild (engine_usage: a new CHECK value). Older code ignores the new
-- tables and still inserts its own engine_usage kinds, so a code rollback needs no data change.
--
-- Per person, not per bot (FAMILY_PHASE: later family users get their own rows). Never a secret,
-- never a copy of an email in the profile itself: only short style lines (agent_harbor/profile.py
-- validates every line). One exception, outside the profile: profile_correction.draft_excerpt keeps
-- the draft the owner corrected (at most 1500 chars) as learning input; it is blanked after 90 days
-- (profile.purge_draft_excerpts, from Coordinator.maintenance; release 2 review).

-- Who has a profile, and the Telegram user whose private chat loads it into sessions.
CREATE TABLE profile_person (
    person TEXT PRIMARY KEY,                  -- 'owner'
    telegram_user_id INTEGER UNIQUE,          -- 1000000001 (the chat whose sessions load it)
    created_at TEXT NOT NULL
);

-- Every version of a profile, never edited or deleted: the current one is the newest row per
-- person. Undo writes a NEW version with the content of the one before (history stays whole).
CREATE TABLE profile_version (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL REFERENCES profile_person (person),
    content TEXT NOT NULL,                    -- JSON {section: [line, ...]} (profile.SECTIONS)
    content_sha256 TEXT NOT NULL,
    parent_id INTEGER REFERENCES profile_version (version_id),
    source TEXT NOT NULL CHECK (source IN ('seed', 'proposal', 'undo')),
    proposal_id INTEGER,                      -- the approved proposal (source 'proposal')
    change TEXT NOT NULL DEFAULT '{}',        -- JSON: what changed, in one line, for /profile history
    created_by TEXT NOT NULL,                 -- 'deploy' | 'telegram:<id>'
    approved_by TEXT NOT NULL,                -- 'telegram:<id>' or, for the seed, 'owner:settings-file'
    created_at TEXT NOT NULL
);
CREATE INDEX profile_version_person ON profile_version (person, version_id);

-- A proposed change. Applied only when the person taps Approve on its card (status 'approved',
-- version_id = the version it made). From Sent mail and corrections (the weekly learning run),
-- from chat ("forget X", "change Y": Shelly's engine tool) or from /profile commands.
CREATE TABLE profile_proposal (
    proposal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL REFERENCES profile_person (person),
    op TEXT NOT NULL CHECK (op IN ('add', 'remove', 'replace')),
    section TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',            -- the new line (add, replace)
    old_text TEXT NOT NULL DEFAULT '',        -- the line it removes or replaces
    reason TEXT NOT NULL DEFAULT '',          -- one plain line: why (never a quote of an email)
    source TEXT NOT NULL CHECK (source IN ('sent_mail', 'correction', 'chat', 'command')),
    support INTEGER NOT NULL DEFAULT 0,       -- how many sent emails / corrections showed it
    payload_sha256 TEXT NOT NULL,             -- what the Approve button is bound to
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected', 'superseded')),
    created_by TEXT NOT NULL,                 -- 'job:<n>' | 'shelly' | 'telegram:<id>'
    task_id INTEGER,
    created_at TEXT NOT NULL,
    posted_at TEXT,                           -- when its card was queued for Telegram
    decided_by TEXT,
    decided_at TEXT,
    version_id INTEGER REFERENCES profile_version (version_id),
    note TEXT                                 -- why it was superseded
);
CREATE INDEX profile_proposal_status ON profile_proposal (person, status, proposal_id);
-- one pending proposal per exact change
CREATE UNIQUE INDEX profile_proposal_pending ON profile_proposal (person, op, section, text, old_text)
    WHERE status = 'pending';

-- A correction: the person changed or rejected a draft (mail card reply / Reject) or said in chat
-- that he would not say it like that. Fed to the next learning run, then marked used.
CREATE TABLE profile_correction (
    correction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL REFERENCES profile_person (person),
    kind TEXT NOT NULL CHECK (kind IN ('mail_change', 'mail_reject', 'chat')),
    note TEXT NOT NULL DEFAULT '',            -- his words (at most 1000 chars)
    draft_excerpt TEXT NOT NULL DEFAULT '',   -- Shelly's draft he corrected (at most 1500 chars; blanked after 90 days)
    task_id INTEGER,
    ask_id INTEGER,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at TEXT,                             -- fed to a learning run
    used_task_id INTEGER
);
CREATE INDEX profile_correction_unused ON profile_correction (person, used_at);

-- Where the Sent-mail learning stopped, per person: newest date_received analysed (epoch seconds).
CREATE TABLE profile_learn_state (
    person TEXT PRIMARY KEY REFERENCES profile_person (person),
    last_sent_at INTEGER,
    last_run_at TEXT,
    analysed INTEGER NOT NULL DEFAULT 0,      -- emails analysed so far (all runs)
    updated_at TEXT NOT NULL
);

-- engine_usage: a learning run counts against the same daily engine budget (decision 11).
CREATE TABLE engine_usage_new (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('triage_mail', 'triage_web', 'profile_learn')),
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    task_id INTEGER REFERENCES task (task_id),
    cost_usd REAL,
    created_at TEXT NOT NULL,
    UNIQUE (task_id, kind)
);
INSERT INTO engine_usage_new SELECT * FROM engine_usage;
DROP TABLE engine_usage;
ALTER TABLE engine_usage_new RENAME TO engine_usage;
CREATE INDEX engine_usage_day ON engine_usage (owner, day);
