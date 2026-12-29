-- task 0099 (N0 foundation), owner X1 (0103): the mail actions ledger (handoff 2026-10-29 section
-- 5 item 2). Additive; empty until X1 ships. Addresses are stored lower case. No message text is
-- stored (decision 13); `reasons` holds the verdict's plain reasons (SPF/DKIM/DMARC results,
-- history counts), never header values that could carry tokens.

CREATE TABLE mail_action (
    action_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',          -- the Mail account (allowlist id or address)
    message_id TEXT,                           -- the Message-ID header (NULL for block by address)
    sender TEXT,                               -- From address, lower case
    sender_domain TEXT,                        -- From domain, lower case
    action TEXT NOT NULL CHECK (action IN ('auth','junk','unjunk','block','unblock','unsubscribe','delete')),
    verdict TEXT CHECK (verdict IN ('legitimate','spam')),
    reasons TEXT NOT NULL DEFAULT '[]',        -- JSON list of plain reasons
    level TEXT CHECK (level IN ('silent','tell','ask')),
    approval_id TEXT,                          -- delete: 'ask-<n>' or the engine approval id
    origin TEXT NOT NULL DEFAULT 'chat' CHECK (origin IN ('chat','act','triage','replan','command','undo')),
    task_id INTEGER REFERENCES task (task_id),
    outcome TEXT NOT NULL DEFAULT 'pending' CHECK (outcome IN ('pending','queued','done','refused',
        'failed','helper_too_old','not_needed')),
    error TEXT,
    undo_state TEXT NOT NULL DEFAULT 'none' CHECK (undo_state IN ('none','available','undone','expired')),
    undo_of INTEGER REFERENCES mail_action (action_id),
    engine_action_id INTEGER,                  -- engine_action row that carries [Undo]
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    done_at TEXT
);
CREATE INDEX mail_action_scope ON mail_action (person, scope, created_at);
CREATE INDEX mail_action_message ON mail_action (message_id);
CREATE INDEX mail_action_outcome ON mail_action (outcome, created_at);

-- Honoured by triage before the model (engine/email_path.py, one filter call): a blocked sender's
-- mail never reaches a model. The Mail rule "Agent Harbor block: <address>" mirrors it.
CREATE TABLE sender_block (
    block_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    address TEXT NOT NULL,                     -- lower case address, or a domain when kind = 'domain'
    kind TEXT NOT NULL DEFAULT 'address' CHECK (kind IN ('address','domain')),
    reason TEXT NOT NULL DEFAULT '',
    rule_name TEXT,                            -- 'Agent Harbor block: <address>'
    mail_action_id INTEGER REFERENCES mail_action (action_id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','removed')),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    removed_at TEXT
);
CREATE UNIQUE INDEX sender_block_active ON sender_block (person, scope, address) WHERE status = 'active';

-- One row per unsubscribe try (the safety rule of item 2). URL host only, never the path or query
-- (they hold tokens); response bodies are never kept, only the status code.
CREATE TABLE unsubscribe_attempt (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    mail_action_id INTEGER REFERENCES mail_action (action_id),
    message_id TEXT NOT NULL,
    sender_domain TEXT,
    verdict TEXT NOT NULL CHECK (verdict IN ('legitimate','spam')),
    method TEXT NOT NULL CHECK (method IN ('one_click','mailto','browser','none')),
    url_host TEXT,
    status_code INTEGER,
    outcome TEXT NOT NULL CHECK (outcome IN ('sent','approval_pending','refused','failed','no_header',
        'needs_browser','skipped_spam')),
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX unsubscribe_attempt_scope ON unsubscribe_attempt (person, scope, created_at);
