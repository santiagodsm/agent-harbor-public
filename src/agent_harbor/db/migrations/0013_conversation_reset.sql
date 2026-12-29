-- 2026-10-27 task 0021 (/new): a fresh conversation in the same topic without deleting history.
-- After /new, an agent's context only uses what came after the boundary:
--   context_floor_message_id  messages with message_id <= this are not sent as recent history
--   context_floor_summary_id  summaries with summary_id <= this are not used
--   context_floor_task_id     tasks with task_id <= this (queued or running at /new) never store
--                             their Claude session as the topic's active one
-- The active Claude session is retired (kept) at /new, so the next task starts a new session.
ALTER TABLE conversation ADD COLUMN context_floor_message_id INTEGER;
ALTER TABLE conversation ADD COLUMN context_floor_summary_id INTEGER;
ALTER TABLE conversation ADD COLUMN context_floor_task_id INTEGER;
