-- task 0099 (N0 foundation), owner F1 (0100; F2 0101 writes the replan columns): one row per
-- failed execution or job run (handoff 2026-10-29 section 5 item 1.1). Additive; empty until F1
-- ships. Written only by the coordinator (plain code) from the worker's report; never silent.
-- No secrets: tools_tried holds command or MCP names with counts, never arguments.

CREATE TABLE run_failure (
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
        'needs_setup','permission','budget','bug','unknown')),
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
    updated_at TEXT NOT NULL
);
CREATE INDEX run_failure_task ON run_failure (task_id);
CREATE INDEX run_failure_original ON run_failure (original_task_id);
CREATE INDEX run_failure_job ON run_failure (job_id, created_at);
CREATE INDEX run_failure_scope ON run_failure (person, scope, status, created_at);
CREATE INDEX run_failure_created ON run_failure (created_at);
CREATE INDEX run_failure_signature ON run_failure (error_signature);
