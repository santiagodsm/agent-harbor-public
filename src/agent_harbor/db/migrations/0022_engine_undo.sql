-- 2026-10-28 review fix (tasks 0060/0061): a reminder or event Shelly writes into the FAMILY
-- calendar or list is "tell": one Pilot line with [Undo]. Pressing it queues one engine task of the
-- new mode `undo` (the mini worker removes Shelly's own item through harbor-mac, by its
-- harbor://action/ URL). SQLite cannot alter a CHECK, so engine_task is rebuilt with the same
-- columns and rows; only the mode list grows. Rollback: older code never creates `undo` rows and
-- never leases them (cancel any open ones as in OPERATIONS 25.7).
CREATE TABLE engine_task_new (
    task_id INTEGER PRIMARY KEY REFERENCES task (task_id),
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('watch', 'send', 'answer', 'undo')),
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    action_id INTEGER REFERENCES engine_action (action_id),
    approval_id TEXT,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'done', 'failed', 'cancelled')),
    created_at TEXT NOT NULL,
    finished_at TEXT
);
INSERT INTO engine_task_new (task_id, caller, scope, owner, mode, job_id, run_id, action_id, approval_id,
                             state, created_at, finished_at)
SELECT task_id, caller, scope, owner, mode, job_id, run_id, action_id, approval_id, state, created_at,
       finished_at
FROM engine_task;
DROP TABLE engine_task;
ALTER TABLE engine_task_new RENAME TO engine_task;
CREATE INDEX engine_task_job ON engine_task (job_id, state);
