-- 2026-10-27 backlog build, W15 (task 0049): the email path (the design notes, 2, 4, 5,
-- 6, 7.3; the design notes). Additive only: new tables, one view, new nullable columns.
-- Ships dark: no rows. The email watcher job is created only after the owner's permissions session
-- (OPERATIONS 25.4); until then nothing reads this.
--
-- Every new table carries caller, scope and owner (PA 2.7), like migrations 0017 and 0018.

-- One row per engine task (a chat-kind task with required_capability 'engine_email', so the task
-- table needs no new kind and no rebuild). mode:
--   watch  one run of a mail watcher: probe, triage, executor (worker), recorded by the coordinator
--   send   one approved mail.send (parked on an Ask approval until the owner answers)
--   answer one triage question routed to Ask-the owner (parked until he answers)
CREATE TABLE engine_task (
    task_id INTEGER PRIMARY KEY REFERENCES task (task_id),
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('watch', 'send', 'answer')),
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    action_id INTEGER REFERENCES engine_action (action_id),
    approval_id TEXT,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'done', 'failed', 'cancelled')),
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX engine_task_job ON engine_task (job_id, state);

-- What Agent Harbor keeps about an email (decision 13): Mail's ids, the Message-ID header, sender,
-- subject, date and Shelly's summary. Never the body (it stays in Mail's own store).
CREATE TABLE mail_item (
    item_id INTEGER PRIMARY KEY REFERENCES seen_item (item_id),
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    job_id INTEGER REFERENCES job (job_id),
    account TEXT NOT NULL,
    mailbox TEXT NOT NULL,                  -- INBOX | Shelly (Shelly = "handle this" from the owner)
    mail_rowid INTEGER,
    message_id TEXT NOT NULL,
    sender_address TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    date_received INTEGER,                  -- epoch seconds, as Mail stores it
    attachments TEXT NOT NULL DEFAULT '[]', -- JSON: name, content_type, size (no content)
    state TEXT NOT NULL CHECK (state IN ('triaged', 'filtered', 'baseline', 'no_body')),
    relevance TEXT,                         -- act | info | ignore (triage)
    category TEXT,
    summary TEXT,                           -- Shelly's one-line summary (<= 300 chars)
    matter_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX mail_item_message ON mail_item (message_id);

-- Connector health per scope (PA 6.3): 'failing' after harbor-mac answered not_authorized (or the
-- helper is missing), or the Mail store format changed. A failing connector is not retried until
-- The owner resets it after a setup session (OPERATIONS 25.5).
CREATE TABLE engine_connector (
    connector TEXT NOT NULL,                -- mail_store | harbor_mac:calendars | harbor_mac:reminders | harbor_mac:mail
    scope TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('ok', 'failing')),
    reason TEXT,
    since TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (connector, scope)
);

-- Approvals of exact mail.send payloads (risky item 1). One row per action that needs the owner's
-- OK; the decision itself lives in the Ask request (ask_request, migration 0015), never here.
-- payload_hash is the helper's hash of the exact message (OPERATIONS 13.2):
--   sha256(json.dumps({"action": "mail.send", "to", "cc", "bcc", "subject", "body", "from"},
--          sort_keys=True, separators=(",", ":"), ensure_ascii=False))
CREATE TABLE engine_approval (
    approval_id TEXT PRIMARY KEY,           -- 32 hex chars (helper accepts [A-Za-z0-9_-]{1,64})
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('mail.send')),
    payload_hash TEXT NOT NULL,
    action_id INTEGER NOT NULL REFERENCES engine_action (action_id),
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    ask_id INTEGER REFERENCES ask_request (ask_id),
    expires_at INTEGER NOT NULL,            -- epoch seconds (the Ask question's expiry)
    used_at TEXT,                           -- set by the executor after the send was attempted
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX engine_approval_action ON engine_approval (action_id);

-- The contract `harbor-mac mail send` reads, read-only (OPERATIONS 13.2):
--   SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval WHERE approval_id = ?
-- decision is derived from the Ask request bound to the same task: 'approved' only when the owner
-- pressed Approve on that exact question (hash-checked by AskDesk.answer). Anything else is
-- 'pending', 'rejected', 'expired' or 'cancelled', and the helper refuses to send.
CREATE VIEW harbor_mac_approval AS
SELECT
    e.approval_id AS approval_id,
    e.action AS action,
    e.payload_hash AS payload_hash,
    CASE
        WHEN a.ask_id IS NULL THEN 'pending'
        WHEN a.kind = 'approval' AND a.answer_choice = 'approve'
             AND a.status IN ('answered', 'resumed') THEN 'approved'
        WHEN a.answer_choice = 'reject' THEN 'rejected'
        WHEN a.status IN ('expired', 'cancelled') THEN a.status
        ELSE 'pending'
    END AS decision,
    e.expires_at AS expires_at,
    e.used_at AS used_at
FROM engine_approval e
LEFT JOIN ask_request a ON a.ask_id = e.ask_id AND a.task_id = e.task_id;

-- engine_action (0017) gains: why the executor decided what it did, the approval it waits on, and
-- the engine task that carried it.
ALTER TABLE engine_action ADD COLUMN reason TEXT;
ALTER TABLE engine_action ADD COLUMN approval_id TEXT;
ALTER TABLE engine_action ADD COLUMN task_id INTEGER;

-- watch_cursor (0017) gains the lower date bound of a 7-day rescan still in progress.
ALTER TABLE watch_cursor ADD COLUMN mail_since INTEGER;
