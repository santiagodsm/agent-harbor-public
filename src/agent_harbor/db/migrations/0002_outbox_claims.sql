-- Outbox delivery claims (review 2026-10-25, finding 2): a row is claimed atomically
-- (status 'sending' + a random claim_token) before any Bot API call, and per-chunk progress is
-- recorded so a failure on chunk N never resends chunks before N. SQLite cannot alter a CHECK
-- constraint, so the table is rebuilt (nothing references outbound_message).
CREATE TABLE outbound_message_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_thread_id INTEGER,
    text TEXT NOT NULL,
    conversation_id INTEGER,
    task_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'reply',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    telegram_message_id INTEGER,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    claim_token TEXT,
    claimed_at TEXT,
    chunks_sent INTEGER NOT NULL DEFAULT 0
);
INSERT INTO outbound_message_new (id, chat_id, message_thread_id, text, conversation_id, task_id, kind,
    status, attempts, last_error, telegram_message_id, created_at, sent_at)
  SELECT id, chat_id, message_thread_id, text, conversation_id, task_id, kind,
    status, attempts, last_error, telegram_message_id, created_at, sent_at FROM outbound_message;
DROP TABLE outbound_message;
ALTER TABLE outbound_message_new RENAME TO outbound_message;
CREATE INDEX outbound_pending ON outbound_message (status, id);
