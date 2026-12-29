-- Night 1 W1 (task 0033): the Ask-the owner tool (the design notes, 4.3, 2.7).
-- Additive only: one new table. A task that asks is parked in the existing 'waiting_for_approval'
-- status (no task table rebuild); its lease is released at once and it is re-queued for the same
-- worker when the owner answers.
--
-- ask_request: one question (or one approval of an exact action) from an agent session.
--   payload_hash  sha256 of the exact question payload (task, kind, question, options, free text,
--                 action). Buttons carry a prefix of it; an answer must match it (bound to the payload).
--   action_hash   approvals only: sha256(tool + "\n" + exact text) of the action; delivered to the
--                 resumed run as a single-use grant the risky-actions hook accepts once.
--   status        pending -> answered -> resumed (the resume lease consumed the answer, once);
--                 pending -> expired | cancelled. At most one open (pending/answered) per task.
--   caller/scope  who asked and whose data (PA 2.7); who may answer is derived from the scope by
--                 the coordinator, never from model text.
CREATE TABLE ask_request (
    ask_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    execution_id INTEGER REFERENCES execution (execution_id),
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    agent_id TEXT NOT NULL,                 -- the worker that asked: the resume runs there
    caller TEXT NOT NULL,                   -- the agent name (shelly, inky, family:...)
    scope TEXT NOT NULL DEFAULT 'personal',
    kind TEXT NOT NULL CHECK (kind IN ('question', 'approval')),
    question TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '[]',     -- JSON list of button labels
    free_text INTEGER NOT NULL DEFAULT 1,
    why TEXT,
    action TEXT,                            -- approvals: JSON {"tool", "text", "summary"}
    payload_hash TEXT NOT NULL,
    action_hash TEXT,
    session_id TEXT,                        -- the Claude session to resume
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'answered', 'resumed', 'expired', 'cancelled')),
    answer TEXT,
    answer_choice TEXT,                     -- option label, 'approve', 'reject', or NULL (free text)
    answered_by TEXT,
    answered_at TEXT,
    resumed_execution_id INTEGER,
    outbound_id INTEGER,                    -- the question message (for replies and the edit)
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE UNIQUE INDEX ask_request_one_open ON ask_request (task_id) WHERE status IN ('pending', 'answered');
CREATE INDEX ask_request_conversation ON ask_request (conversation_id, status);
