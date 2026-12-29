-- task 0064: project channel for external programs (the design notes).
-- Additive only: three new tables. Older code ignores them (rollback needs no data change).
--
-- project_channel: one external program allowed to post into ONE project folder's Telegram topic.
--   token_sha256  sha256 of the program's bearer token. The token itself lives only in a 0600 file
--                 (~/agent-harbor/config/projects/<slug>.token); the coordinator never stores it.
--   machine/name/path  the project folder (project_binding's key: scope, chat, machine, name).
CREATE TABLE project_channel (
    channel_id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL DEFAULT 'personal',
    machine TEXT NOT NULL,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- channel_post: what a program posted (an excerpt, for the context of Shelly's sessions in the topic).
CREATE TABLE channel_post (
    post_id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL REFERENCES project_channel (channel_id),
    conversation_id INTEGER REFERENCES conversation (conversation_id),
    kind TEXT NOT NULL CHECK (kind IN ('text', 'document', 'ask')),
    title TEXT,
    excerpt TEXT NOT NULL DEFAULT '',
    filename TEXT,
    bytes INTEGER NOT NULL DEFAULT 0,
    outbound_id INTEGER,
    telegram_message_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX channel_post_channel ON channel_post (channel_id, post_id);

-- channel_ask: a question from a program (the Ask tool's rules: buttons and/or free text, only the
-- scope's answerers, payload hash on the buttons, single use, expiry). No task: the program polls.
--   status  pending -> answered | expired | cancelled (Dismiss button)
CREATE TABLE channel_ask (
    ask_id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL REFERENCES project_channel (channel_id),
    conversation_id INTEGER NOT NULL REFERENCES conversation (conversation_id),
    scope TEXT NOT NULL DEFAULT 'personal',
    question TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '[]',
    free_text INTEGER NOT NULL DEFAULT 1,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'answered', 'expired', 'cancelled')),
    answer TEXT,
    answer_choice TEXT,
    answered_by TEXT,
    answered_at TEXT,
    fetched_at TEXT,
    outbound_id INTEGER,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX channel_ask_conversation ON channel_ask (conversation_id, status);
CREATE INDEX channel_ask_channel ON channel_ask (channel_id, status);
