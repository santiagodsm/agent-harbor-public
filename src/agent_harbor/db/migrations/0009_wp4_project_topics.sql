-- WP4 (night 2026-10-26): /projects. A Telegram forum topic bound permanently to one project
-- directory on one machine. Caller-neutral: `scope` names the bot/caller (the personal bot uses
-- 'personal'; a future family bot uses its own scope), so bindings never mix between callers.
-- (Merge note: if another branch also adds 0009, renumber this file to the next free number.)

CREATE TABLE project_binding (
    binding_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL DEFAULT 'personal',
    machine TEXT NOT NULL,                   -- worker agent id that owns the directory
    name TEXT NOT NULL,                      -- directory name under that machine's projects root
    path TEXT NOT NULL,                      -- absolute path on that machine
    chat_id INTEGER NOT NULL,
    message_thread_id INTEGER NOT NULL,
    topic_key TEXT NOT NULL,                 -- the topic row (chat_id, topic_key) it created
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (scope, chat_id, machine, name),
    UNIQUE (scope, chat_id, message_thread_id)
);

-- The project directories each worker last reported (heartbeat), for machines whose disk the
-- coordinator cannot read itself (the MacBook). Names only.
CREATE TABLE machine_project_listing (
    agent_id TEXT PRIMARY KEY,
    root TEXT NOT NULL,
    names TEXT NOT NULL,                     -- JSON list of directory names
    reported_at TEXT NOT NULL
);
