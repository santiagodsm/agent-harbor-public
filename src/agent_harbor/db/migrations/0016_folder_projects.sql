-- 2026-10-27 task 0039 (night 1, W7): folder projects become codable.
-- Additive only. A /projects folder on the Mac mini (HomeData/Projects) gets an authoritative
-- harbor bare repo, is registered as a project and its topic is bound to that project.
-- MacBook folders are deferred (NIGHT_PLAN Q4).

-- One onboarding attempt. States:
--   checking   check task queued/running on the folder's worker (read-only checks + secret scan)
--   ready      check passed; waiting for the owner's confirm button
--   creating   confirmed; the coordinator runs `harbor-merge create-repo <repo>` through the door
--   publishing publish task on the worker: push main as task/onboard-<id>, origin -> gateway
--   seeding    the coordinator runs `create-repo <repo> --seed-branch ... --seed-sha ...`, then
--              registers the project and binds the topic
--   done | stopped (reason says why) | cancelled
CREATE TABLE folder_onboard (
    onboard_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL DEFAULT 'personal',
    binding_id INTEGER NOT NULL,            -- project_binding row (no FK: unbind may drop it)
    machine TEXT NOT NULL,
    folder_name TEXT NOT NULL,
    path TEXT NOT NULL,
    repo TEXT NOT NULL CHECK (repo GLOB '[a-z0-9]*' AND repo NOT GLOB '*[^a-z0-9-]*'),
    chat_id INTEGER NOT NULL,
    message_thread_id INTEGER,
    state TEXT NOT NULL CHECK (state IN ('checking', 'ready', 'creating', 'publishing', 'seeding',
                                         'done', 'stopped', 'cancelled')),
    check_task_id INTEGER,
    publish_task_id INTEGER,
    branch TEXT,                            -- task/onboard-<onboard_id>
    main_sha TEXT,                          -- the folder's main the check passed on
    test_command TEXT,
    test_command_source TEXT,               -- 'detected' | 'owner'
    summary TEXT,                           -- JSON from the check (counts, previous origin)
    reason TEXT,                            -- why it stopped
    requested_by TEXT NOT NULL,
    confirmed_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- at most one live attempt per folder
CREATE UNIQUE INDEX folder_onboard_live ON folder_onboard (machine, path)
    WHERE state NOT IN ('done', 'stopped', 'cancelled');
CREATE INDEX folder_onboard_check_task ON folder_onboard (check_task_id);
CREATE INDEX folder_onboard_publish_task ON folder_onboard (publish_task_id);

-- the registered project a folder topic belongs to once it is codable
ALTER TABLE project_binding ADD COLUMN project TEXT;
-- the onboarded working folder of a project (a clone of the bare repo, origin = gateway)
ALTER TABLE project ADD COLUMN folder_path TEXT;
