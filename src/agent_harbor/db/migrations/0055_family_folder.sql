-- task 0140 (WP9, NIGHT_HANDOFF_2026-11-15 section 3b): the Family Folder bridge's own tables, folded
-- in at integration 0138 (WP9 created them with CREATE IF NOT EXISTS; same SQL, unchanged). Numbered
-- 0055, not 0056: 0055 was left unused by WP4 and the runner requires gapless numbers (0056 stays
-- reserved for event triggers). All additive: new tables only; code older than 0140 ignores them.
--
-- ff_file: last listing + text per folder file; ff_entry: entries by stable key (author, status);
-- ff_question: question cards for Owner; ff_intent: writes planned for the worker; ff_write: each
-- write done (ids, sha256 before/after); ff_step: one worker step (check, classify, catchup, write,
-- confirm) with its cost; ff_state: small key/value state (catch-up, prune month, local error).
--
-- Rollback (before going back to code older than 0140, coordinator stopped; the tables may also
-- stay, old code ignores them):
--     DROP TABLE IF EXISTS ff_question;
--     DROP TABLE IF EXISTS ff_entry;
--     DROP TABLE IF EXISTS ff_file;
--     DROP TABLE IF EXISTS ff_intent;
--     DROP TABLE IF EXISTS ff_write;
--     DROP TABLE IF EXISTS ff_step;
--     DROP TABLE IF EXISTS ff_state;
--     DELETE FROM schema_migration WHERE version=55;
-- End of rollback.

CREATE TABLE IF NOT EXISTS ff_file (
    folder_id TEXT NOT NULL, title TEXT NOT NULL, file_id TEXT, modified TEXT, etag TEXT, size INTEGER,
    last_user TEXT, head_rev TEXT, head_user TEXT, sha256 TEXT, content TEXT, read_at TEXT,
    PRIMARY KEY (folder_id, title));
CREATE TABLE IF NOT EXISTS ff_entry (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id TEXT NOT NULL, file TEXT NOT NULL,
    entry_key TEXT NOT NULL, path TEXT, entry_date TEXT, text TEXT NOT NULL,
    author TEXT NOT NULL CHECK (author IN ('andrea','owner_side','harbor')),
    status TEXT NOT NULL CHECK (status IN ('indexed','new','classifying','classified','gone')),
    kind TEXT, title TEXT, signal_id INTEGER, first_seen TEXT NOT NULL,
    UNIQUE (folder_id, file, entry_key));
CREATE TABLE IF NOT EXISTS ff_question (
    q_id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id INTEGER NOT NULL REFERENCES ff_entry (entry_id),
    question TEXT NOT NULL, options TEXT NOT NULL, phash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('held','sent','answered','later')),
    held_until TEXT, sent_at TEXT, answer TEXT, answered_at TEXT, today INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS ff_intent (
    intent_id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id TEXT NOT NULL, origin TEXT NOT NULL,
    body TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN
        ('pending','running','written','skipped','no_writer','blocked','failed')),
    why TEXT, attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, done_at TEXT);
CREATE TABLE IF NOT EXISTS ff_write (
    write_id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id TEXT NOT NULL, file TEXT NOT NULL,
    old_id TEXT, new_id TEXT, sha_before TEXT, sha_after TEXT, rev_after TEXT, intents TEXT,
    entry_keys TEXT, dry_run INTEGER NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ff_step (
    step_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, mode TEXT NOT NULL, folder_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('open','done','failed')), cost_usd REAL, changed INTEGER,
    error TEXT, created_at TEXT NOT NULL, done_at TEXT);
CREATE TABLE IF NOT EXISTS ff_state (key TEXT PRIMARY KEY, value TEXT);
