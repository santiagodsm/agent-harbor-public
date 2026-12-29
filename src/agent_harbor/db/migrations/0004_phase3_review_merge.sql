-- Phase 3: coordinator-driven review, test and merge pipeline with Telegram approvals.
-- The evidence itself (change_request, review, test_run, approval, merge_record) stays in the
-- harbor-merge tables (gateway/schema_agent.sql) in this same agent.sqlite; the tables below
-- only track the coordinator's side of the workflow. No table name overlaps harbor-merge's.

-- ---- project: the reviewer's test command ------------------------------------------------------
ALTER TABLE project ADD COLUMN test_command TEXT NOT NULL DEFAULT 'uv run pytest -q';

-- ---- task: kind 'review'; never-assign-to agent; links to the change under review ---------------
CREATE TABLE task_new (
    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    kind TEXT NOT NULL DEFAULT 'chat' CHECK (kind IN ('chat', 'dev', 'review')),
    prompt TEXT NOT NULL,
    target_agent TEXT,                       -- NULL = any worker with the required capability
    required_capability TEXT NOT NULL DEFAULT 'chat',
    status TEXT NOT NULL CHECK (status IN (
        'draft', 'queued', 'assigned', 'running', 'waiting_for_dependency', 'waiting_for_approval',
        'reconciling', 'blocked', 'failed', 'cancelled', 'completed')),
    fence INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    source_update_id INTEGER UNIQUE,
    project TEXT REFERENCES project (name),
    branch TEXT,                             -- dev: task/<id>-<slug> (follow-ups reuse it); review: the branch under review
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
    exclude_agent TEXT,                      -- never leased to this agent (review: the author)
    track_id INTEGER,                        -- change_track this task belongs to (review, follow-up dev)
    review_sha TEXT,                         -- review: the exact commit to review
    parent_task_id INTEGER,                  -- follow-up dev: the task whose branch it continues
    sync_main INTEGER NOT NULL DEFAULT 0     -- follow-up dev: merge main into the branch (no model run)
);
INSERT INTO task_new (task_id, conversation_id, kind, prompt, target_agent, required_capability, status,
    fence, attempts, source_update_id, project, branch, base_sha, commit_sha, result, error,
    reconciling_since, needs_attention, attention_reason, attention_notified_at, created_at, updated_at)
  SELECT task_id, conversation_id, kind, prompt, target_agent, required_capability, status,
    fence, attempts, source_update_id, project, branch, base_sha, commit_sha, result, error,
    reconciling_since, needs_attention, attention_reason, attention_notified_at, created_at, updated_at
  FROM task;
DROP TABLE task;
ALTER TABLE task_new RENAME TO task;
CREATE INDEX task_queue ON task (status, target_agent, task_id);

-- ---- change_track: one per change request (harbor-merge change_id) -------------------------------
CREATE TABLE change_track (
    track_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id INTEGER,                       -- harbor-merge change_request.change_id once opened
    project TEXT NOT NULL REFERENCES project (name),
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    author_agent TEXT NOT NULL,              -- from the worker token; harbor-merge cross-checks it
    origin_task_id INTEGER NOT NULL,
    conversation_id INTEGER NOT NULL,
    head_sha TEXT NOT NULL,                  -- latest pushed commit; a new push resets the review
    head_task_id INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'opening', 'reviewing', 'evaluating', 'awaiting_approval', 'approved',
        'changes_requested', 'merged', 'rejected', 'blocked')),
    review_task_id INTEGER,
    round INTEGER NOT NULL DEFAULT 1,
    risk TEXT,
    merged_sha TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX change_track_one_active ON change_track (repo, branch)
    WHERE state NOT IN ('merged', 'rejected');

-- ---- review_report: what the reviewer's worker reported (identity = its token) -------------------
CREATE TABLE review_report (
    report_id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id INTEGER NOT NULL REFERENCES change_track (track_id),
    task_id INTEGER NOT NULL,
    execution_id INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    sha TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('approve', 'request_changes')),
    tests_passed INTEGER NOT NULL CHECK (tests_passed IN (0, 1)),
    findings TEXT,                           -- JSON list
    summary TEXT,
    test_command TEXT,
    test_output_hash TEXT,
    test_exit_code INTEGER,
    review_branch TEXT,
    review_branch_pushed INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,                            -- recorded | stale | changes_requested | denied: ...
    created_at TEXT NOT NULL
);

-- ---- approval_request: a Telegram approval for one exact merge action ----------------------------
CREATE TABLE approval_request (
    approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id INTEGER NOT NULL REFERENCES change_track (track_id),
    change_id INTEGER NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    action_hash TEXT NOT NULL,               -- = harbor-merge action-hash <repo> <branch> <sha>
    risk_reasons TEXT,                       -- JSON list
    files TEXT,                              -- JSON list
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'approved', 'rejected', 'changes_requested', 'expired', 'stale', 'merged', 'failed')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    harbor_approval_id INTEGER,
    detail TEXT
);
CREATE UNIQUE INDEX approval_request_one_pending ON approval_request (track_id) WHERE status = 'pending';

-- ---- outbound: inline keyboards (approval buttons) ----------------------------------------------
ALTER TABLE outbound_message ADD COLUMN reply_markup TEXT;   -- JSON InlineKeyboardMarkup
