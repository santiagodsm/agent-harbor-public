-- Phase 1 coordinator schema in agent.sqlite. Coexists with the harbor-merge evidence tables
-- (gateway/schema_agent.sql: change_request, review, test_run, approval, merge_record,
-- merge_audit); no table name overlaps. Agent identities are API-token identities.

CREATE TABLE agent (
    agent_id TEXT PRIMARY KEY,               -- mini-worker | macbook-worker (from the bearer token)
    display_name TEXT NOT NULL,
    hostname TEXT,                           -- informational, as reported
    platform TEXT,
    protocol_version INTEGER,
    claude_version TEXT,
    capabilities TEXT,                       -- JSON
    status TEXT NOT NULL DEFAULT 'unknown' CHECK (status IN ('unknown', 'online', 'offline')),
    registered_at TEXT,
    last_heartbeat TEXT
);

CREATE TABLE topic (
    chat_id INTEGER NOT NULL,
    topic_key TEXT NOT NULL,                 -- all_agents | mac_mini | macbook | alerts
    message_thread_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    target_agent TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, topic_key),
    UNIQUE (chat_id, message_thread_id)
);

CREATE TABLE conversation (
    conversation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_thread_id INTEGER NOT NULL DEFAULT 0,   -- 0 = the chat outside any topic
    topic_key TEXT,
    title TEXT NOT NULL,
    project_id TEXT,
    preferred_agent TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (chat_id, message_thread_id)
);

CREATE TABLE session (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,                -- Claude Code session id (per worker + working dir)
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    agent_id TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    started_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL
);
CREATE UNIQUE INDEX session_one_active ON session (conversation_id, agent_id) WHERE status = 'active';

CREATE TABLE task (
    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    kind TEXT NOT NULL DEFAULT 'chat',
    prompt TEXT NOT NULL,
    target_agent TEXT,                       -- NULL = any worker
    status TEXT NOT NULL CHECK (status IN ('queued', 'leased', 'running', 'completed', 'failed', 'cancelled')),
    fence INTEGER NOT NULL DEFAULT 0,        -- current fencing token; bumps on every lease
    attempts INTEGER NOT NULL DEFAULT 0,
    source_update_id INTEGER UNIQUE,         -- Telegram update that created it (dedupe)
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX task_queue ON task (status, target_agent, task_id);

CREATE TABLE execution (
    execution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    agent_id TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('leased', 'running', 'completed', 'failed', 'expired', 'superseded')),
    leased_at TEXT NOT NULL,
    lease_expires_at TEXT NOT NULL,
    ended_at TEXT,
    resume_session_id TEXT,
    session_id TEXT,
    cost_usd REAL,
    num_turns INTEGER,
    duration_ms INTEGER,
    claude_version TEXT,
    result TEXT,
    error TEXT,
    UNIQUE (task_id, fencing_token)
);

CREATE TABLE message (
    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    author TEXT NOT NULL,                    -- user | coordinator | <agent_id>
    task_id INTEGER,
    text TEXT NOT NULL,
    telegram_message_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX message_conv ON message (conversation_id, message_id);

CREATE TABLE telegram_update (
    update_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    from_user_id INTEGER,
    chat_id INTEGER,
    payload TEXT NOT NULL,                   -- raw update JSON, for crash recovery
    status TEXT NOT NULL CHECK (status IN ('received', 'processed', 'rejected', 'failed')),
    received_at TEXT NOT NULL,
    processed_at TEXT
);

CREATE TABLE outbound_message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_thread_id INTEGER,
    text TEXT NOT NULL,
    conversation_id INTEGER,
    task_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'reply',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    telegram_message_id INTEGER,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE INDEX outbound_pending ON outbound_message (status, id);

CREATE TABLE audit_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    operation TEXT NOT NULL,
    entity TEXT,
    result TEXT NOT NULL,
    metadata TEXT                            -- JSON, never secrets
);
