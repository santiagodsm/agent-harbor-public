-- Phase 5: local models and operations (ARCHITECTURE.md §4.4, §11).
-- task kind 'local' (a bounded capability class routed by agent_harbor.coordinator.router to a
-- benchmarked local model or to the cloud), the routing decision on the task, the escalation link
-- (a failed local attempt -> one cloud attempt; both executions stay recorded), and per execution
-- the model that actually ran, the route and the validator outcome.

CREATE TABLE task_new (
    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    kind TEXT NOT NULL DEFAULT 'chat' CHECK (kind IN ('chat', 'dev', 'review', 'plan', 'local')),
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
    capability_class TEXT,                   -- local tasks: log_summary | extract_json | classify
    route TEXT CHECK (route IS NULL OR route IN ('local', 'cloud')),
    local_model TEXT,                        -- the router's model choice for route 'local'
    route_reason TEXT,
    escalated_from INTEGER,                  -- the failed local task this cloud attempt replaces
    UNIQUE (spawned_by, child_key)
);
INSERT INTO task_new (task_id, conversation_id, kind, prompt, target_agent, required_capability, status,
    fence, attempts, source_update_id, project, branch, base_sha, commit_sha, result, error,
    reconciling_since, needs_attention, attention_reason, attention_notified_at, created_at, updated_at,
    exclude_agent, track_id, review_sha, parent_task_id, sync_main, spawned_by, child_key, aggregate, aggregated_at)
  SELECT task_id, conversation_id, kind, prompt, target_agent, required_capability, status,
    fence, attempts, source_update_id, project, branch, base_sha, commit_sha, result, error,
    reconciling_since, needs_attention, attention_reason, attention_notified_at, created_at, updated_at,
    exclude_agent, track_id, review_sha, parent_task_id, sync_main, spawned_by, child_key, aggregate, aggregated_at
  FROM task;
DROP TABLE task;
ALTER TABLE task_new RENAME TO task;
CREATE INDEX task_queue ON task (status, target_agent, task_id);
CREATE INDEX task_spawned_by ON task (spawned_by);

CREATE INDEX task_escalated_from ON task (escalated_from);

ALTER TABLE execution ADD COLUMN model TEXT;
ALTER TABLE execution ADD COLUMN route TEXT;
ALTER TABLE execution ADD COLUMN validation TEXT;   -- JSON {ok, reasons} from the worker's validator
ALTER TABLE execution ADD COLUMN local_detail TEXT; -- JSON: backend, guard, latency, tokens
