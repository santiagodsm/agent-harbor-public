-- task 0077 (P1 foundation): engine_usage gains the awareness kinds and the model that ran
-- (the design notes: cost per role and model in /usage and the weekly review).
-- One table rebuild (SQLite cannot alter a CHECK), the 0026 precedent. Every old row and kind is
-- kept; rows are copied with an explicit column list (never SELECT *). `model` is nullable, so the
-- old code (bd05be9) still inserts its rows unchanged; old rows keep model NULL.

CREATE TABLE engine_usage_new (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('triage_mail', 'triage_web', 'profile_learn', 'learn',
        'consolidate', 'brief', 'tracker', 'calendar', 'data_map')),
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    task_id INTEGER REFERENCES task (task_id),
    cost_usd REAL,
    created_at TEXT NOT NULL,
    model TEXT,                                -- 'sonnet' | 'opus' (NULL: before 0034, or unknown)
    UNIQUE (task_id, kind)
);
INSERT INTO engine_usage_new (usage_id, caller, scope, owner, day, kind, job_id, run_id, task_id,
                              cost_usd, created_at)
SELECT usage_id, caller, scope, owner, day, kind, job_id, run_id, task_id, cost_usd, created_at
FROM engine_usage;
DROP TABLE engine_usage;
ALTER TABLE engine_usage_new RENAME TO engine_usage;
CREATE INDEX engine_usage_day ON engine_usage (owner, day);
