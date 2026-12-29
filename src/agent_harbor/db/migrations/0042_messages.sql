-- task 0099 (N0 foundation), owner M1 (0106; M2 0108 and M4 0109 write the triage and send
-- columns): text messages (the design notes, 4, 6, 7). Additive; empty
-- until M1 ships. No text is ever stored (design 3.5, decision 13): seen texts are `seen_item`
-- rows (source 'messages:<account>', external_id 'msg:<guid>'). The reader's cursor lives in
-- `watch_cursor` of the messages watch job (mail_rowid = chat.db ROWID, store_file_id =
-- '<device>:<inode>' of chat.db), like the mail watcher. Handles are normalised (E.164 for phones,
-- lower case for emails). Names and group names are T3 data.

CREATE TABLE text_chat (
    chat_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    chat_guid TEXT NOT NULL,                   -- chat.guid (group = ';+;' in the guid)
    kind TEXT NOT NULL CHECK (kind IN ('direct','group')),
    service TEXT,                              -- 'iMessage' | 'SMS' | 'RCS'
    display_name TEXT,                         -- group name (T3, quoted data)
    participants TEXT NOT NULL DEFAULT '[]',   -- JSON list of normalised handles
    muted INTEGER NOT NULL DEFAULT 0 CHECK (muted IN (0, 1)),       -- design 7.2 mute_chat
    spam INTEGER NOT NULL DEFAULT 0 CHECK (spam IN (0, 1)),         -- marked spam on our side (7.2)
    handled INTEGER NOT NULL DEFAULT 0 CHECK (handled IN (0, 1)),   -- mark_handled / "delete" asked
    needs_reply_since TEXT,                    -- open "needs reply" (6.3); NULL = none open
    needs_reply_signal_id INTEGER,             -- the attention signal of that item
    nudged_at TEXT,                            -- the one reminder after messages.reply_nudge_h
    last_inbound_at TEXT,
    last_outbound_at TEXT,                     -- latest is_from_me = 1 time seen (never its text)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (person, scope, chat_guid)
);
CREATE INDEX text_chat_reply ON text_chat (person, scope, needs_reply_since);

-- handle -> contact cache (design 3.4), refreshed from the Contacts store reader in the worker
CREATE TABLE text_handle (
    handle_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    handle TEXT NOT NULL,                      -- normalised
    sender_kind TEXT NOT NULL CHECK (sender_kind IN ('contact','short_code','unknown')),
    contact_name TEXT,                         -- T3 data, shown quoted
    contact_ref TEXT,                          -- Contacts store identifier
    relation TEXT,                             -- from memory ('wife'), shown as "Andy (wife)"
    important INTEGER NOT NULL DEFAULT 0 CHECK (important IN (0, 1)),  -- in messages.important
    refreshed_at TEXT NOT NULL,
    UNIQUE (person, scope, handle)
);
