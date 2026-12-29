-- task 0099 (N0 foundation): engine_usage accepts the kinds of the 2026-10-29 night (handoff
-- section 7): replan (F1/F2 failure diagnosis), job_repair (F3), mail_auth (X1, if a model step is
-- ever used; the verdict is plain code today), triage_text (M2), school (S1), travel (S2),
-- subscriptions (S3), action_tracker (S4). One table rebuild (SQLite cannot alter a CHECK), the
-- 0034 precedent: every old row and kind is kept, rows are copied with an explicit column list
-- (never SELECT *), the columns are unchanged, so the old code (05ada84, and bd05be9's insert
-- without `model`) still inserts its rows. The daily caps stay 80 runs / USD 10 (engine/budget.py).

CREATE TABLE engine_usage_new (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('triage_mail', 'triage_web', 'profile_learn', 'learn',
        'consolidate', 'brief', 'tracker', 'calendar', 'data_map',
        'replan', 'job_repair', 'mail_auth', 'triage_text', 'school', 'travel', 'subscriptions',
        'action_tracker')),
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    task_id INTEGER REFERENCES task (task_id),
    cost_usd REAL,
    created_at TEXT NOT NULL,
    model TEXT,                                -- 'sonnet' | 'opus' (NULL: before 0034, or unknown)
    UNIQUE (task_id, kind)
);
INSERT INTO engine_usage_new (usage_id, caller, scope, owner, day, kind, job_id, run_id, task_id,
                              cost_usd, created_at, model)
SELECT usage_id, caller, scope, owner, day, kind, job_id, run_id, task_id, cost_usd, created_at, model
FROM engine_usage;
DROP TABLE engine_usage;
ALTER TABLE engine_usage_new RENAME TO engine_usage;
CREATE INDEX engine_usage_day ON engine_usage (owner, day);
