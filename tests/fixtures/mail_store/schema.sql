-- Test stand-in for Apple Mail's `~/Library/Mail/V10/MailData/Envelope Index` (SQLite).
-- Built from the publicly known V10-era layout, NOT dumped from a real store (night 1,
-- 2026-10-27: no TCC risk, Mail on the mini is not set up yet). The supervised setup session
-- (the design notes step 8) checks the real store; if it differs, update this file
-- together with REQUIRED_COLUMNS in src/agent_harbor/connectors/mail_store.py.
-- Dates are Unix epoch seconds. mailboxes.url is "<scheme>://<account id>/<mailbox path>".

CREATE TABLE subjects (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    subject COLLATE RTRIM,
    normalized_subject COLLATE RTRIM
);

CREATE TABLE addresses (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    address COLLATE NOCASE,
    comment,
    UNIQUE (address, comment)
);

CREATE TABLE mailboxes (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    url UNIQUE,
    total_count INTEGER NOT NULL DEFAULT 0,
    unread_count INTEGER NOT NULL DEFAULT 0,
    unseen_count INTEGER NOT NULL DEFAULT 0,
    deleted_count INTEGER NOT NULL DEFAULT 0,
    unread_count_adjusted_for_duplicates INTEGER NOT NULL DEFAULT 0,
    change_identifier,
    source INTEGER,
    alleged_change_identifier
);

CREATE TABLE message_global_data (
    ROWID INTEGER PRIMARY KEY,
    message_id INTEGER UNIQUE,
    message_id_header COLLATE BINARY,
    follow_up_start_date INTEGER,
    follow_up_end_date INTEGER,
    download_state INTEGER NOT NULL DEFAULT 0,
    read_later_date INTEGER,
    send_later_date INTEGER,
    validation_state INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE messages (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL DEFAULT 0,
    global_message_id INTEGER NOT NULL,
    remote_id INTEGER,
    document_id TEXT,
    sender INTEGER,
    subject_prefix,
    subject INTEGER NOT NULL,
    summary INTEGER,
    date_sent INTEGER,
    date_received INTEGER,
    mailbox INTEGER NOT NULL,
    remote_mailbox INTEGER,
    flags INTEGER NOT NULL DEFAULT 0,
    read INTEGER NOT NULL DEFAULT 0,
    flagged INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    conversation_id INTEGER NOT NULL DEFAULT 0,
    date_last_viewed INTEGER,
    list_id_hash INTEGER,
    unsubscribe_type INTEGER,
    searchable_message INTEGER,
    display_date INTEGER,
    color TEXT,
    type INTEGER,
    fuzzy_ancestor INTEGER,
    automated_conversation INTEGER DEFAULT 0,
    root_status INTEGER DEFAULT -1,
    flag_color INTEGER,
    is_urgent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE recipients (
    ROWID INTEGER PRIMARY KEY,
    message INTEGER NOT NULL,
    address INTEGER NOT NULL,
    type INTEGER,
    position INTEGER
);

-- Gmail labels (task 0060): Gmail accounts store each message once under
-- `imap://<acct>/%5BGmail%5D/All%20Mail`; INBOX/Shelly membership is a row here (the Gmail INBOX
-- mailbox has no rows in messages.mailbox). Optional for the reader: a store without it still works.
-- Matches the real mini store (task 0060 live check, 2026-10-28).
CREATE TABLE labels (
    message_id INTEGER REFERENCES messages(ROWID) ON DELETE CASCADE,
    mailbox_id INTEGER REFERENCES mailboxes(ROWID) ON DELETE CASCADE,
    PRIMARY KEY (message_id, mailbox_id)
) WITHOUT ROWID;

CREATE INDEX labels_mailbox_id_index ON labels (mailbox_id);
CREATE INDEX messages_mailbox_index ON messages (mailbox, date_received);
CREATE INDEX messages_global_message_id_index ON messages (global_message_id);
