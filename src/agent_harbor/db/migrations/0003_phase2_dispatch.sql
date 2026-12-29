-- Phase 2: task states per ARCHITECTURE.md §6, reconciliation instead of blind requeue, worker
-- journal replay with exactly-once completion, registered projects for write-capable dev tasks.
-- SQLite cannot alter CHECK constraints, so task, execution and agent are rebuilt (12-step
-- procedure; migrate() runs migrations with foreign_keys OFF and checks them afterwards).

-- ---- agent: 'unreachable' (missed heartbeats) is distinct from 'offline' -------------------
CREATE TABLE agent_new (
    agent_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    hostname TEXT,
    platform TEXT,
    protocol_version INTEGER,
    claude_version TEXT,
    capabilities TEXT,                       -- JSON
    status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (status IN ('unknown', 'online', 'offline', 'unreachable')),
    registered_at TEXT,
    last_heartbeat TEXT,
    unreachable_since TEXT
);
INSERT INTO agent_new (agent_id, display_name, hostname, platform, protocol_version, claude_version,
    capabilities, status, registered_at, last_heartbeat)
  SELECT agent_id, display_name, hostname, platform, protocol_version, claude_version, capabilities,
    CASE status WHEN 'offline' THEN 'unreachable' ELSE status END, registered_at, last_heartbeat
  FROM agent;
DROP TABLE agent;
ALTER TABLE agent_new RENAME TO agent;

-- ---- task: the eleven states of §6 ------------------------------------------------------------
CREATE TABLE task_new (
    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    kind TEXT NOT NULL DEFAULT 'chat' CHECK (kind IN ('chat', 'dev')),
    prompt TEXT NOT NULL,
    target_agent TEXT,                       -- NULL = any worker with the required capability
    required_capability TEXT NOT NULL DEFAULT 'chat',
    status TEXT NOT NULL CHECK (status IN (
        'draft', 'queued', 'assigned', 'running', 'waiting_for_dependency', 'waiting_for_approval',
        'reconciling', 'blocked', 'failed', 'cancelled', 'completed')),
    fence INTEGER NOT NULL DEFAULT 0,        -- current fencing token; bumps on every lease
    attempts INTEGER NOT NULL DEFAULT 0,
    source_update_id INTEGER UNIQUE,         -- Telegram update that created it (dedupe)
    project TEXT REFERENCES project (name),  -- dev tasks only
    branch TEXT,                             -- dev tasks: task/<id>-<slug>
    base_sha TEXT,
    commit_sha TEXT,
    result TEXT,
    error TEXT,
    reconciling_since TEXT,
    needs_attention INTEGER NOT NULL DEFAULT 0,
    attention_reason TEXT,
    attention_notified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE project (
    name TEXT PRIMARY KEY CHECK (name GLOB '[a-z0-9]*' AND name NOT GLOB '*[^a-z0-9._-]*'),
    gateway_repo TEXT NOT NULL CHECK (gateway_repo NOT GLOB '*[^a-z0-9._-]*'),
    default_branch TEXT NOT NULL DEFAULT 'main',
    allowed_paths TEXT NOT NULL DEFAULT '["*"]',   -- JSON list of fnmatch patterns
    registered_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
INSERT INTO project (name, gateway_repo, default_branch, allowed_paths, registered_by, created_at)
  VALUES ('agent-harbor-sandbox', 'agent-harbor-sandbox', 'main', '["*"]', 'telegram:1000000001',
          strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));

INSERT INTO task_new (task_id, conversation_id, kind, prompt, target_agent, status, fence, attempts,
    source_update_id, result, error, created_at, updated_at)
  SELECT task_id, conversation_id, kind, prompt, target_agent,
    CASE status WHEN 'leased' THEN 'assigned' ELSE status END,
    fence, attempts, source_update_id, result, error, created_at, updated_at
  FROM task;
DROP TABLE task;
ALTER TABLE task_new RENAME TO task;
CREATE INDEX task_queue ON task (status, target_agent, task_id);

-- ---- execution: 'reconciling' keeps the fence valid while the outcome is unknown --------------
CREATE TABLE execution_new (
    execution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    agent_id TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    attempt INTEGER,
    status TEXT NOT NULL CHECK (status IN (
        'leased', 'running', 'reconciling', 'completed', 'failed', 'expired', 'superseded', 'cancelled')),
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
    pid INTEGER,
    branch TEXT,
    base_sha TEXT,
    commit_sha TEXT,
    accepted_via TEXT,                       -- complete | replay
    replayed_at TEXT,                        -- the worker's journal replay covered this execution
    UNIQUE (task_id, fencing_token)
);
INSERT INTO execution_new (execution_id, task_id, agent_id, fencing_token, status, leased_at,
    lease_expires_at, ended_at, resume_session_id, session_id, cost_usd, num_turns, duration_ms,
    claude_version, result, error)
  SELECT execution_id, task_id, agent_id, fencing_token, status, leased_at, lease_expires_at, ended_at,
    resume_session_id, session_id, cost_usd, num_turns, duration_ms, claude_version, result, error
  FROM execution;
DROP TABLE execution;
ALTER TABLE execution_new RENAME TO execution;

-- ---- exactly-once completion: idempotency key = "<execution_id>:<fencing_token>" ---------------
CREATE TABLE completion_receipt (
    idempotency_key TEXT PRIMARY KEY,
    execution_id INTEGER NOT NULL REFERENCES execution (execution_id),
    task_id INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    via TEXT NOT NULL CHECK (via IN ('complete', 'replay')),
    status TEXT NOT NULL,
    accepted_at TEXT NOT NULL
);
INSERT INTO completion_receipt (idempotency_key, execution_id, task_id, agent_id, via, status, accepted_at)
  SELECT execution_id || ':' || fencing_token, execution_id, task_id, agent_id, 'complete', status,
    COALESCE(ended_at, leased_at)
  FROM execution WHERE status IN ('completed', 'failed');
