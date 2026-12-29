-- 2026-10-27 task 0018 (Telegram HTML): rows that the pre-0018 gateway had already started to send
-- (chunks_sent > 0, not yet sent) were cut with the old plain-text split. Their chunk indexes do
-- not match the new HTML split, so resuming them with HTML would skip or repeat text. This flag
-- marks them at deploy time; the gateway finishes them with the old split, as plain text.
ALTER TABLE outbound_message ADD COLUMN legacy_plain_split INTEGER NOT NULL DEFAULT 0;
UPDATE outbound_message SET legacy_plain_split = 1 WHERE status IN ('pending', 'sending') AND chunks_sent > 0;
