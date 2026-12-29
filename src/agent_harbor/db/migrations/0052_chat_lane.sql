-- task 0130 (WP1, chat experience design 3.2, 3.4, 4.3, 6.1): the chat lane and the columns the
-- other night packages build on. All additive (ADD COLUMN with constant defaults, new indexes): code
-- older than 0130 (2805aa7) ignores every new column, and its inserts still work because each new
-- column has a default or is nullable.
--
-- 1. task.lane / task.priority (WP1). 'chat' = a turn the owner is waiting for (submit_chat, dev from
--    chat, asks resuming a chat, fast-path handoffs): leased by the chat lane worker (mini-chat), or by
--    the batch worker only when the lane has not heartbeated for 60 s. 'batch' = everything else.
--    lease_next orders by (priority, task_id); 0 = chat, 10 = default. Old rows: lane 'batch',
--    priority 10 (served exactly as before).
-- 2. conversation.model_seen_message_id / model_seen_outbound_id (WP2 timeline cursors): the newest
--    message / outbound_message row the model has seen in this topic. Backfilled to the current
--    newest rows, so the first turn after the deploy does not replay the whole history as "posted
--    since your last reply".
-- 3. message.reply_to_telegram_id (WP3 card binding: the Telegram message this one replies to) and
--    message.attachment_json (WP8 photo turns: JSON {"kind","path","mime","width","height",...}).
-- 4. execution.stop_requested (WP5 stop): ISO time the stop was asked, NULL = not stopped. The next
--    progress tick / stream post of that execution gets 409 "stopped".
-- 5. outbound_message.edit_message_id (WP5 edit fallback): the placeholder Telegram message the first
--    chunk of this reply replaces (editMessageText) instead of sending a new message.
--
-- Rollback (before going back to code older than 0130; the 0126b rule: never leave the database at a
-- schema the code does not know): the columns may stay (old code ignores them). To drop them, with
-- the coordinator stopped:
--     DROP INDEX IF EXISTS task_lane_queue;
--     ALTER TABLE task DROP COLUMN lane;
--     ALTER TABLE task DROP COLUMN priority;
--     ALTER TABLE conversation DROP COLUMN model_seen_message_id;
--     ALTER TABLE conversation DROP COLUMN model_seen_outbound_id;
--     ALTER TABLE message DROP COLUMN reply_to_telegram_id;
--     ALTER TABLE message DROP COLUMN attachment_json;
--     ALTER TABLE execution DROP COLUMN stop_requested;
--     ALTER TABLE outbound_message DROP COLUMN edit_message_id;
--     DELETE FROM schema_migration WHERE version=52;
-- End of rollback.

ALTER TABLE task ADD COLUMN lane TEXT NOT NULL DEFAULT 'batch' CHECK (lane IN ('batch', 'chat'));
ALTER TABLE task ADD COLUMN priority INTEGER NOT NULL DEFAULT 10;
CREATE INDEX task_lane_queue ON task (status, lane, priority, task_id);

ALTER TABLE conversation ADD COLUMN model_seen_message_id INTEGER;
ALTER TABLE conversation ADD COLUMN model_seen_outbound_id INTEGER;
UPDATE conversation SET
    model_seen_message_id = (SELECT MAX(m.message_id) FROM message m
                             WHERE m.conversation_id = conversation.conversation_id),
    model_seen_outbound_id = (SELECT MAX(o.id) FROM outbound_message o
                              WHERE o.conversation_id = conversation.conversation_id
                                 OR (o.chat_id = conversation.chat_id
                                     AND COALESCE(o.message_thread_id, 0) = conversation.message_thread_id));

ALTER TABLE message ADD COLUMN reply_to_telegram_id INTEGER;
ALTER TABLE message ADD COLUMN attachment_json TEXT;

ALTER TABLE execution ADD COLUMN stop_requested TEXT;

ALTER TABLE outbound_message ADD COLUMN edit_message_id INTEGER;
