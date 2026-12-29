-- task 0099 (N0 foundation), owner B1 (0107; B2 0110 and B3 0111 write the grant flow): the
-- browser takeover and watch grants (the design notes, 7.5) and one row per
-- browser host run. Additive; empty until B1 ships. The raw token exists only in the button URL;
-- here only its sha256. Sites are domains only. The Ask kind 'takeover' was added in 0041.
-- Audit stays in `audit_event` (design 9); this file adds the index the browser.* lookups use.

CREATE TABLE browser_grant (
    grant_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    task_id INTEGER NOT NULL REFERENCES task (task_id),
    mode TEXT NOT NULL CHECK (mode IN ('takeover','watch')),
    token_hash TEXT NOT NULL UNIQUE,           -- sha256 hex of the 32-byte random token
    site TEXT NOT NULL,                        -- domain only
    reason TEXT NOT NULL DEFAULT '',           -- captcha | login | verify | watch
    ask_id INTEGER,                            -- takeover: the Ask row (kind 'takeover')
    message_id INTEGER,                        -- watch: the quiet card (edited to "closed")
    session_id INTEGER,                        -- browser_session row
    opened_by INTEGER,                         -- Telegram user id that opened it
    tailnet_login TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,                  -- takeover 20 min unanswered; session 15 min from open
    opened_at TEXT,
    extended_at TEXT,                          -- the one +15 min extension
    closed_at TEXT,
    outcome TEXT CHECK (outcome IN ('handed_back','expired','skipped','stopped','closed','refused'))
);
CREATE INDEX browser_grant_task ON browser_grant (task_id);
CREATE INDEX browser_grant_open ON browser_grant (person, scope, closed_at, expires_at);

-- One row per browser host launch (design 4.1-4.3, 9): what ran, for whom, and why it closed.
CREATE TABLE browser_session (
    session_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    task_id INTEGER REFERENCES task (task_id),
    profile_key TEXT NOT NULL,                 -- 'owner', 'family-shared', 'throwaway:<n>'
    throwaway INTEGER NOT NULL DEFAULT 0 CHECK (throwaway IN (0, 1)),  -- unsubscribe fallback
    ports TEXT NOT NULL DEFAULT '{}',          -- JSON {"https": 8443, "backend": 8747}
    rss_kb_launch INTEGER,
    rss_kb_peak INTEGER,
    deadline_at TEXT,
    started_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT CHECK (close_reason IN ('done','idle','deadline','memory','reaper','error'))
);
CREATE INDEX browser_session_task ON browser_session (task_id);
CREATE INDEX browser_session_scope ON browser_session (person, scope, started_at);

CREATE INDEX audit_event_operation ON audit_event (operation, ts);
