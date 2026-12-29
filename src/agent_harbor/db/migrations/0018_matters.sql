-- 2026-10-27 backlog build, W13 (task 0047): matters, their history and links, the change log
-- behind [Undo], and the daily digest record (the design notes, 1.4, 2.2, 7).
-- Additive only. Ships with no rows: matters are created by W14 (engine tool) and W15 (email path)
-- through agent_harbor.engine.matters, or by hand.
--
-- Every table carries caller, scope and owner (PA 2.7, decision 14), like migration 0017.

-- One durable responsibility Shelly owns (PA 1.2).
CREATE TABLE matter (
    matter_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    creator TEXT NOT NULL,                   -- 'owner' or the agent that opened it
    origin TEXT NOT NULL,                    -- owner | shelly | triage | job:<id> | mail:<id> ...
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',           -- free label: insurance, school, bill, travel ...
    state TEXT NOT NULL
        CHECK (state IN ('open', 'waiting_on_owner', 'waiting_on_other', 'scheduled', 'done',
                         'dropped')),
    next_action TEXT NOT NULL DEFAULT '',
    next_action_at TEXT,
    due_at TEXT,
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    summary TEXT NOT NULL DEFAULT '',
    closed_at TEXT,                          -- set when it goes done/dropped, cleared on reopen
    woke_at TEXT,                            -- the next_action_at already announced as due
    -- Telegram card (written by the gateway; the engine only sets card_state)
    card_state TEXT NOT NULL DEFAULT 'post' CHECK (card_state IN ('none', 'post', 'edit')),
    card_loud INTEGER NOT NULL DEFAULT 0,    -- 1: the pending change is a real one (notify)
    card_note TEXT,                          -- one line about the pending real change
    card_outbound_id INTEGER,
    own_thread_id INTEGER,                   -- its own topic, only after [Thread]
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- PA 1.2: every state except done/dropped has a next action date
    CHECK (state IN ('done', 'dropped') OR next_action_at IS NOT NULL)
);
CREATE INDEX matter_scope_state ON matter (scope, state, next_action_at);
CREATE INDEX matter_card ON matter (card_state);

-- Append-only history of a matter (PA 1.2): what happened and who did it (origin of every action).
CREATE TABLE matter_event (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    matter_id INTEGER NOT NULL REFERENCES matter (matter_id) ON DELETE CASCADE,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    actor TEXT NOT NULL,                     -- telegram:<id> | shelly | engine ...
    origin TEXT NOT NULL,
    type TEXT NOT NULL,                      -- opened | changed | note | linked | unlinked | undo | ...
    text TEXT NOT NULL DEFAULT '',
    data TEXT,                               -- JSON, small
    change_id INTEGER,                       -- the engine_change behind it, when undoable
    at TEXT NOT NULL
);
CREATE INDEX matter_event_matter ON matter_event (matter_id, event_id);

-- What a matter is tied to: emails, threads, files, events, URLs, jobs (PA 1.2).
CREATE TABLE matter_link (
    link_id INTEGER PRIMARY KEY AUTOINCREMENT,
    matter_id INTEGER NOT NULL REFERENCES matter (matter_id) ON DELETE CASCADE,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    kind TEXT NOT NULL
        CHECK (kind IN ('email', 'thread', 'file', 'event', 'reminder', 'url', 'job', 'task', 'note')),
    ref TEXT NOT NULL,                       -- Message-ID, catalog file id, event id, URL, job id ...
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (matter_id, kind, ref)
);
CREATE INDEX matter_link_ref ON matter_link (kind, ref);

-- Every undoable change to a matter or a job (decision 16: confirmed in one line with [Undo]).
-- before/after hold only the fields that changed; undo restores 'before' when the entity still
-- matches 'after' (nobody changed it since).
CREATE TABLE engine_change (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    actor TEXT NOT NULL,
    origin TEXT NOT NULL,
    entity TEXT NOT NULL,                    -- matter:<id> | job:<id> | link:<id>
    op TEXT NOT NULL,
    before TEXT NOT NULL,                    -- JSON
    after TEXT NOT NULL,                     -- JSON
    at TEXT NOT NULL,
    undone_at TEXT,
    undone_by TEXT
);
CREATE INDEX engine_change_entity ON engine_change (entity, change_id);

-- One row per scope and local day the 07:30 digest was considered (PA 1.4, decision 6). items = 0:
-- nothing to say, nothing sent. Unique per day: a restart never sends a second digest.
CREATE TABLE matter_digest (
    digest_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    day TEXT NOT NULL,                       -- local date, YYYY-MM-DD
    items INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    UNIQUE (scope, day)
);
