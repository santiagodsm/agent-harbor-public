-- task 0099 (N0 foundation), owner H1 (0104) and B2 (0110): approvals for the harbor-mac 1.5 actions
-- `mail.delete` and `messages.send` (handoff 2026-10-29 section 7).
--
-- Checked against 0024: the `harbor_mac_approval` view itself needs no change. Its chat branch
-- ('ask-<n>') already passes `ask_request.send_action` through as the action (a free TEXT column,
-- no CHECK), so 'mail.delete' and 'messages.send' work there as they are.
-- What does need a change: the engine branch reads `engine_approval.action`, whose 0019 CHECK
-- allows only 'mail.send'. An engine-path approval (the triage executor: a text reply, M2; a
-- mail delete, X1) could not be written. So `engine_approval` is rebuilt (the 0034 precedent,
-- explicit column list, every row kept, columns unchanged) with the CHECK widened to
-- ('mail.send', 'mail.delete', 'messages.send'), and the view is recreated exactly as 0024 left it
-- (it depends on the table). The helper's read contract is unchanged:
--   SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval WHERE approval_id = ?
-- Also here, because it touches the same view (one rebuild of it, not two): `ask_request.kind`
-- gains 'takeover' (the design notes, owner B2 0110: the Ask card that opens
-- the browser viewer). Same rebuild rule: explicit column list (0015 plus 0023's send_hash,
-- send_used_at and 0024's send_action), every row and id kept, both indexes and 0023's trigger
-- `ask_send_used_on_task_end` recreated unchanged. A takeover grant is never an approval: the
-- view only ever says 'approved' for kind = 'approval'.
-- Rollback: the old code only writes 'mail.send' and kinds question / approval, which the wider
-- CHECKs accept; the columns are unchanged.

DROP VIEW harbor_mac_approval;
DROP TRIGGER ask_send_used_on_task_end;

CREATE TABLE ask_request_new (
    ask_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    execution_id INTEGER REFERENCES execution (execution_id),
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    agent_id TEXT NOT NULL,                 -- the worker that asked: the resume runs there
    caller TEXT NOT NULL,                   -- the agent name (shelly, inky, family:...)
    scope TEXT NOT NULL DEFAULT 'personal',
    kind TEXT NOT NULL CHECK (kind IN ('question', 'approval', 'takeover')),
    question TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '[]',     -- JSON list of button labels
    free_text INTEGER NOT NULL DEFAULT 1,
    why TEXT,
    action TEXT,                            -- approvals: JSON {"tool", "text", "summary"}; takeover: {"grant_id", "site", "reason"}
    payload_hash TEXT NOT NULL,
    action_hash TEXT,
    session_id TEXT,                        -- the Claude session to resume
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'answered', 'resumed', 'expired', 'cancelled')),
    answer TEXT,
    answer_choice TEXT,                     -- option label, 'approve', 'reject', 'handed_back', or NULL
    answered_by TEXT,
    answered_at TEXT,
    resumed_execution_id INTEGER,
    outbound_id INTEGER,                    -- the question message (for replies and the edit)
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    send_hash TEXT,                         -- 0023
    send_used_at TEXT,                      -- 0023
    send_action TEXT                        -- 0024: 'mail.send', 'contacts.add', ..., 'mail.delete', 'messages.send'
);
INSERT INTO ask_request_new (ask_id, task_id, execution_id, conversation_id, agent_id, caller, scope, kind,
                             question, options, free_text, why, action, payload_hash, action_hash,
                             session_id, status, answer, answer_choice, answered_by, answered_at,
                             resumed_execution_id, outbound_id, created_at, expires_at, send_hash,
                             send_used_at, send_action)
SELECT ask_id, task_id, execution_id, conversation_id, agent_id, caller, scope, kind, question, options,
       free_text, why, action, payload_hash, action_hash, session_id, status, answer, answer_choice,
       answered_by, answered_at, resumed_execution_id, outbound_id, created_at, expires_at, send_hash,
       send_used_at, send_action
FROM ask_request;
DROP TABLE ask_request;
ALTER TABLE ask_request_new RENAME TO ask_request;
CREATE UNIQUE INDEX ask_request_one_open ON ask_request (task_id) WHERE status IN ('pending', 'answered');
CREATE INDEX ask_request_conversation ON ask_request (conversation_id, status);

-- = 0023's trigger, unchanged
CREATE TRIGGER ask_send_used_on_task_end
AFTER UPDATE OF status ON task
WHEN NEW.status IN ('cancelled', 'failed', 'completed')
BEGIN
    UPDATE ask_request SET send_used_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
    WHERE task_id = NEW.task_id AND send_hash IS NOT NULL AND send_used_at IS NULL;
END;

CREATE TABLE engine_approval_new (
    approval_id TEXT PRIMARY KEY,           -- 32 hex chars (helper accepts [A-Za-z0-9_-]{1,64})
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('mail.send', 'mail.delete', 'messages.send')),
    payload_hash TEXT NOT NULL,
    action_id INTEGER NOT NULL REFERENCES engine_action (action_id),
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    ask_id INTEGER REFERENCES ask_request (ask_id),
    expires_at INTEGER NOT NULL,            -- epoch seconds (the Ask question's expiry)
    used_at TEXT,                           -- set by the executor after the send was attempted
    created_at TEXT NOT NULL
);
INSERT INTO engine_approval_new (approval_id, caller, scope, owner, action, payload_hash, action_id,
                                 task_id, ask_id, expires_at, used_at, created_at)
SELECT approval_id, caller, scope, owner, action, payload_hash, action_id, task_id, ask_id, expires_at,
       used_at, created_at
FROM engine_approval;
DROP TABLE engine_approval;
ALTER TABLE engine_approval_new RENAME TO engine_approval;
CREATE UNIQUE INDEX engine_approval_action ON engine_approval (action_id);

-- = 0024's view, unchanged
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
LEFT JOIN ask_request a ON a.ask_id = e.ask_id AND a.task_id = e.task_id
UNION ALL
SELECT
    'ask-' || a.ask_id AS approval_id,
    COALESCE(a.send_action, 'mail.send') AS action,
    a.send_hash AS payload_hash,
    CASE
        WHEN a.kind = 'approval' AND a.answer_choice = 'approve'
             AND a.status IN ('answered', 'resumed') THEN 'approved'
        WHEN a.answer_choice = 'reject' THEN 'rejected'
        WHEN a.status IN ('expired', 'cancelled') THEN a.status
        ELSE 'pending'
    END AS decision,
    CASE
        WHEN a.answered_at IS NOT NULL THEN CAST(strftime('%s', a.answered_at) AS INTEGER) + 2700
        ELSE CAST(strftime('%s', a.expires_at) AS INTEGER)
    END AS expires_at,
    a.send_used_at AS used_at
FROM ask_request a
WHERE a.send_hash IS NOT NULL;
