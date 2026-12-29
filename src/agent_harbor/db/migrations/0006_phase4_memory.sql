-- Phase 4: shared project memory and multi-agent collaboration (ARCHITECTURE.md §5, §8).
-- Context is assembled by the worker (never the coordinator); the coordinator stores what the
-- worker reports: which file revision, summary or session supplied the context of each execution
-- (context_provenance), the project documents read at that revision (project_document, for
-- search), conversation summaries and session lineage (summary rollover), structured agent
-- messages, child tasks with dependencies, and a search index (search_doc; an FTS5 index over it
-- is created at runtime when the SQLite build has FTS5, see Database.ensure_search).

-- ---- task: kind 'plan' (All Agents decomposition), spawn tree, explicit context references -----
CREATE TABLE task_new (
    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    kind TEXT NOT NULL DEFAULT 'chat' CHECK (kind IN ('chat', 'dev', 'review', 'plan')),
    prompt TEXT NOT NULL,
    target_agent TEXT,
    required_capability TEXT NOT NULL DEFAULT 'chat',
    status TEXT NOT NULL CHECK (status IN (
        'draft', 'queued', 'assigned', 'running', 'waiting_for_dependency', 'waiting_for_approval',
        'reconciling', 'blocked', 'failed', 'cancelled', 'completed')),
    fence INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    source_update_id INTEGER UNIQUE,
    project TEXT REFERENCES project (name),
    branch TEXT,
    base_sha TEXT,
    commit_sha TEXT,
    result TEXT,
    error TEXT,
    reconciling_since TEXT,
    needs_attention INTEGER NOT NULL DEFAULT 0,
    attention_reason TEXT,
    attention_notified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    exclude_agent TEXT,
    track_id INTEGER,
    review_sha TEXT,
    parent_task_id INTEGER,
    sync_main INTEGER NOT NULL DEFAULT 0,
    spawned_by INTEGER,                      -- the task that spawned this child task (plan, or any)
    child_key TEXT,                          -- the spawner's name for it (dependency references)
    aggregate INTEGER NOT NULL DEFAULT 0,    -- 1: this task waits for its children, then ONE reply
    aggregated_at TEXT,                      -- when the aggregated reply was queued
    UNIQUE (spawned_by, child_key)
);
INSERT INTO task_new (task_id, conversation_id, kind, prompt, target_agent, required_capability, status,
    fence, attempts, source_update_id, project, branch, base_sha, commit_sha, result, error,
    reconciling_since, needs_attention, attention_reason, attention_notified_at, created_at, updated_at,
    exclude_agent, track_id, review_sha, parent_task_id, sync_main)
  SELECT task_id, conversation_id, kind, prompt, target_agent, required_capability, status,
    fence, attempts, source_update_id, project, branch, base_sha, commit_sha, result, error,
    reconciling_since, needs_attention, attention_reason, attention_notified_at, created_at, updated_at,
    exclude_agent, track_id, review_sha, parent_task_id, sync_main
  FROM task;
DROP TABLE task;
ALTER TABLE task_new RENAME TO task;
CREATE INDEX task_queue ON task (status, target_agent, task_id);
CREATE INDEX task_spawned_by ON task (spawned_by);

-- ---- dependency graph: a task in waiting_for_dependency runs once every dependency completed ----
CREATE TABLE task_dependency (
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    depends_on INTEGER NOT NULL REFERENCES task (task_id),
    PRIMARY KEY (task_id, depends_on),
    CHECK (task_id != depends_on)
);
CREATE INDEX task_dependency_rev ON task_dependency (depends_on);

-- ---- structured agent messages (handoffs, findings, results); sender = the worker token --------
CREATE TABLE agent_message (
    agent_message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id TEXT NOT NULL,            -- groups one exchange (default: task:<id> of the root)
    sender TEXT NOT NULL,                    -- agent id from the bearer token, or 'coordinator'
    receiver TEXT,                           -- an agent id, or NULL = whoever handles the task
    task_id INTEGER REFERENCES task (task_id),
    conversation_id INTEGER,
    project TEXT,
    type TEXT NOT NULL CHECK (type IN ('handoff', 'finding', 'question', 'answer', 'plan', 'result', 'note')),
    payload TEXT NOT NULL,                   -- JSON object
    created_at TEXT NOT NULL
);
CREATE INDEX agent_message_task ON agent_message (task_id, agent_message_id);
CREATE INDEX agent_message_corr ON agent_message (correlation_id, agent_message_id);

-- ---- sessions: lineage and usage for summary rollover --------------------------------------------
ALTER TABLE session ADD COLUMN turns_total INTEGER NOT NULL DEFAULT 0;
ALTER TABLE session ADD COLUMN context_tokens INTEGER NOT NULL DEFAULT 0;   -- last run's input context
ALTER TABLE session ADD COLUMN needs_rollover INTEGER NOT NULL DEFAULT 0;
ALTER TABLE session ADD COLUMN previous_session_id TEXT;                    -- the retired session it replaced
ALTER TABLE session ADD COLUMN summary_id INTEGER;                          -- the summary it was seeded with
ALTER TABLE session ADD COLUMN retired_reason TEXT;

CREATE TABLE conversation_summary (
    summary_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    agent_id TEXT NOT NULL,                  -- the worker that produced it (token identity)
    from_session_id TEXT NOT NULL,           -- the session it summarizes (kept, retired)
    execution_id INTEGER,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX conversation_summary_conv ON conversation_summary (conversation_id, summary_id);

-- ---- provenance: what supplied the context of each execution -----------------------------------
CREATE TABLE context_provenance (
    provenance_id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id INTEGER NOT NULL REFERENCES execution (execution_id),
    task_id INTEGER NOT NULL,
    conversation_id INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    project TEXT,
    source_kind TEXT NOT NULL CHECK (source_kind IN (
        'task_brief', 'summary', 'recent_messages', 'session', 'context_file', 'decisions_file',
        'referenced_file', 'dependency_result', 'handoff')),
    source_ref TEXT NOT NULL,                -- file path, session id, summary:<id>, task:<id>
    revision TEXT,                           -- git commit of main the file was read at
    content_sha256 TEXT,                     -- of the full source (before any truncation)
    bytes_used INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE INDEX context_provenance_exec ON context_provenance (execution_id);

-- ---- project documents as read by a worker at a main revision (CONTEXT.md, DECISIONS.md) --------
CREATE TABLE project_document (
    project TEXT NOT NULL REFERENCES project (name),
    path TEXT NOT NULL,
    revision TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    content TEXT NOT NULL,
    reported_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, path, revision)
);
ALTER TABLE project ADD COLUMN context_revision TEXT;   -- last main revision a worker read context at

-- ---- artifacts (ARCHITECTURE §5): hashes and references, never the bulky content ---------------
CREATE TABLE artifact (
    artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    execution_id INTEGER,
    path_ref TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    creator TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- ---- search: one row per searchable thing, synced incrementally (Database.sync_search) ----------
CREATE TABLE search_doc (
    doc_key TEXT PRIMARY KEY,                -- <kind>:<id>
    kind TEXT NOT NULL,                      -- task | message | decision | commit | artifact | summary | agent_message
    ref_id TEXT NOT NULL,
    task_id INTEGER,
    conversation_id INTEGER,
    project TEXT,
    telegram_message_id INTEGER,
    created_at TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX search_doc_kind ON search_doc (kind, created_at);
CREATE TABLE search_watermark (
    source TEXT PRIMARY KEY,
    mark TEXT NOT NULL
);
