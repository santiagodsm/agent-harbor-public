-- task 0127: Claude login outages (fix 2). Two parts.
--
-- 1. run_failure.cause_class accepts 'login_expired' (Claude Code is logged out on a machine: "Failed
--    to authenticate", "OAuth session expired", "not logged in", "/login"). One table rebuild
--    (SQLite cannot alter a CHECK), the 0037 precedent: every row is copied with an explicit column
--    list (never SELECT *), the columns, their order and failure_id are unchanged (job_repair and
--    action_item reference failure_id), the indexes are recreated as they were.
-- 2. login_outage: one row per machine and outage. Opened by the first login failure, closed by the
--    first successful model run on that machine (or the login probe). `alerted_at` makes the alert
--    one message per outage; `paused_jobs` is the JSON list of job ids this outage paused, so
--    recovery resumes exactly those (never a job the owner paused himself).
--
-- Rollback (before going back to code older than 0127, coordinator stopped; the 0126b rule: never
-- leave the database at a schema the code does not know):
--     UPDATE job SET status='active', consecutive_failures=0, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
--      WHERE status='paused' AND job_id IN (SELECT j.value FROM login_outage o, json_each(o.paused_jobs) j
--                                           WHERE o.resolved_at IS NULL);
--     UPDATE run_failure SET cause_class='unknown' WHERE cause_class='login_expired';
--     DROP TABLE login_outage;
--     DELETE FROM schema_migration WHERE version=51;
-- The wider cause_class CHECK stays (it accepts every old value; reapplying 0051 later rebuilds it
-- again from the same columns).

CREATE TABLE run_failure_new (
    failure_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,                      -- the agent's stable name ('shelly', 'inky', family:...)
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,                       -- the human owner of the scope (engine pattern)
    person TEXT NOT NULL,                      -- whose request it was (profile.person_of_scope)
    agent_id TEXT,                             -- the worker identity that ran it ('mini-worker')
    origin TEXT NOT NULL CHECK (origin IN ('chat','act','run','job','local','engine','preview','other')),
    task_id INTEGER REFERENCES task (task_id),
    execution_id INTEGER REFERENCES execution (execution_id),
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    conversation_id INTEGER,
    task_kind TEXT,                            -- task.kind / capability class ('chat', 'act', ...)
    request TEXT NOT NULL DEFAULT '',          -- the prompt, capped at 2,000 chars
    model TEXT,                                -- 'sonnet' | 'opus' | NULL
    turns_used INTEGER,
    turn_limit INTEGER,
    cost_usd REAL,
    duration_s REAL,
    tools_tried TEXT NOT NULL DEFAULT '[]',    -- JSON [{"name": "harbor-mail recent", "count": 3}]
    error_subtype TEXT,                        -- raw subtype, e.g. 'error_max_turns'
    error_text TEXT,                           -- last error text, capped at 1,000 chars
    exit_code INTEGER,
    last_message TEXT,                         -- the session's last assistant message, capped 1,000
    cause_class TEXT CHECK (cause_class IN ('transient','turn_limit','missing_capability','bad_input',
        'needs_setup','permission','budget','bug','unknown','login_expired')),
    error_signature TEXT,                      -- sha256 hex of cause class + normalized error + tool
    diagnosis TEXT,                            -- JSON of the worker diagnosis step (turn_limit etc.)
    diagnosis_task_id INTEGER REFERENCES task (task_id),
    next_action TEXT CHECK (next_action IN ('retry','resume','diagnose','build_tool','rerun','park',
        'ask','tell','give_up','none')),
    next_action_at TEXT,                       -- backoff time (2, 10, 30 min) or the rerun time
    park_condition TEXT,                       -- needs_setup: e.g. 'helper>=1.5', 'switch:browser'
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','retrying','diagnosing','parked',
        'rerun','resolved','gave_up','dropped')),
    attempt INTEGER NOT NULL DEFAULT 1,        -- 1 = the first failure of this request
    replan_depth INTEGER NOT NULL DEFAULT 0,   -- 0 = original request; a replan child never goes past 2
    parent_failure_id INTEGER REFERENCES run_failure (failure_id),  -- the previous attempt's record
    original_task_id INTEGER REFERENCES task (task_id),  -- the root request (loop guard key)
    rerun_task_id INTEGER REFERENCES task (task_id),     -- retry / rerun / resume task created
    build_task_id INTEGER REFERENCES task (task_id),     -- build-tool task (harbor-tools or dev)
    told_at TEXT,                              -- the one chat line / tell was sent
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    fresh_look TEXT CHECK (fresh_look IN ('granted', 'used'))  -- 0050
);
INSERT INTO run_failure_new (failure_id, caller, scope, owner, person, agent_id, origin, task_id, execution_id, job_id, run_id, conversation_id, task_kind, request, model, turns_used, turn_limit, cost_usd, duration_s, tools_tried, error_subtype, error_text, exit_code, last_message, cause_class, error_signature, diagnosis, diagnosis_task_id, next_action, next_action_at, park_condition, status, attempt, replan_depth, parent_failure_id, original_task_id, rerun_task_id, build_task_id, told_at, resolved_at, created_at, updated_at, fresh_look)
SELECT failure_id, caller, scope, owner, person, agent_id, origin, task_id, execution_id, job_id, run_id, conversation_id, task_kind, request, model, turns_used, turn_limit, cost_usd, duration_s, tools_tried, error_subtype, error_text, exit_code, last_message, cause_class, error_signature, diagnosis, diagnosis_task_id, next_action, next_action_at, park_condition, status, attempt, replan_depth, parent_failure_id, original_task_id, rerun_task_id, build_task_id, told_at, resolved_at, created_at, updated_at, fresh_look
FROM run_failure;
DROP TABLE run_failure;
ALTER TABLE run_failure_new RENAME TO run_failure;
CREATE INDEX run_failure_task ON run_failure (task_id);
CREATE INDEX run_failure_original ON run_failure (original_task_id);
CREATE INDEX run_failure_job ON run_failure (job_id, created_at);
CREATE INDEX run_failure_scope ON run_failure (person, scope, status, created_at);
CREATE INDEX run_failure_created ON run_failure (created_at);
CREATE INDEX run_failure_signature ON run_failure (error_signature);

CREATE TABLE login_outage (
    outage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,                    -- the worker identity ('mini-worker', 'macbook-worker')
    started_at TEXT NOT NULL,
    last_failure_at TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 1,
    last_error TEXT,                           -- trimmed, secret-masked (claude_result.clean)
    first_failure_id INTEGER REFERENCES run_failure (failure_id),
    alerted_at TEXT,                           -- the one "Claude is logged out" message was queued
    paused_jobs TEXT NOT NULL DEFAULT '[]',    -- JSON [job_id, ...] paused by this outage
    probe_task_id INTEGER REFERENCES task (task_id),  -- the latest login probe step
    probe_at TEXT,
    resolved_at TEXT,
    resolved_by TEXT,                          -- 'run:<task_id>' | 'probe:<task_id>' | 'cli:owner'
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX login_outage_open ON login_outage (agent_id) WHERE resolved_at IS NULL;
CREATE INDEX login_outage_agent ON login_outage (agent_id, started_at);
