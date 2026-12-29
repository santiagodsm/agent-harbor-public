-- task 0099 (N0 foundation), owner F3 (0102): job self-repair proposals and what was applied
-- (handoff 2026-10-29 section 5 item 1.7). Additive; empty until F3 ships. One row per diagnosis.
-- `before_json` / `after_json` are JSON snapshots of the job row fields a repair may touch (status, kind,
-- title, schedule, brief, config); [Undo] restores `before_json`. job.kind keeps its 0017 CHECK
-- (watch, run, remind, wake): convert_kind moves between those kinds only.

CREATE TABLE job_repair (
    repair_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    failure_id INTEGER REFERENCES run_failure (failure_id),
    trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('run_failed','consecutive_failures','sweep','manual')),
    diagnosis TEXT NOT NULL DEFAULT '{}',      -- JSON of the worker diagnosis step
    action TEXT NOT NULL CHECK (action IN ('fix_config','convert_kind','drop','pause','none')),
    duplicate_of TEXT,                         -- drop: 'job:<id>' or 'feature:<name>' (today_summary...)
    reason TEXT NOT NULL DEFAULT '',           -- one plain line
    before_json TEXT NOT NULL DEFAULT '{}',    -- JSON snapshot before
    after_json TEXT NOT NULL DEFAULT '{}',     -- JSON snapshot after (the validated patch applied)
    status TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','applied','undone','asked',
        'refused','failed')),
    level TEXT CHECK (level IN ('tell','ask')),
    ask_id INTEGER,                            -- the ask card for risky cases (ask_request.ask_id)
    action_id INTEGER,                         -- engine_action row that carries [Undo]
    diagnosis_task_id INTEGER REFERENCES task (task_id),
    model TEXT,
    cost_usd REAL,
    day TEXT NOT NULL,                         -- local day (at most one repair per job per day)
    hold_until TEXT,                           -- first-start sweep: tell lines held until 07:40
    created_at TEXT NOT NULL,
    applied_at TEXT,
    undone_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX job_repair_job ON job_repair (job_id, day);
CREATE INDEX job_repair_scope ON job_repair (person, scope, status, created_at);
