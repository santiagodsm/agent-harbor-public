-- task 0136 (WP7, chat experience design section 7): the usage ledger and the budget guard state.
-- All additive (new tables, new indexes, one INSERT backfill): code older than 0136 ignores them.
--
-- 1. llm_call: one row per model call.
--    path: 'fast' (direct Claude API, chat lane), 'chat_cli' (claude -p chat turn in the chat
--    lane), 'handoff' (claude -p run started by a fast-path handoff), 'batch' (other claude -p
--    chat-kind work: jobs, triage, routines), 'dev', 'review', 'other' (plan, local, unknown).
--    cost_kind: 'real' = billed per token on the API key (fast path); 'notional' = what Claude Code
--    reports for a subscription run (no money changes hands). The page never adds the two.
--    Token columns are NULL when unknown (backfilled rows); cost_usd is NULL only when nothing was
--    reported. input_tokens excludes cache reads and writes (the API's own split).
-- 2. budget_state: one row per month (his time zone, 'YYYY-MM'): when the 80% Pushover went out
--    and when 100% was reached (the fast path then falls back to the CLI path). One alert each,
--    once a month.
-- 3. Backfill: every execution since 2026-10-26 with a reported cost becomes one notional row
--    (cost only). execution_id is UNIQUE among notional rows so a re-delivered completion or a
--    re-run backfill never counts twice.
--
-- Rollback (before going back to code older than 0136): the tables may stay (old code ignores
-- them). To drop them, with the coordinator stopped:
--     DROP TABLE IF EXISTS llm_call;
--     DROP TABLE IF EXISTS budget_state;
--     DELETE FROM schema_migration WHERE version=54;
-- End of rollback.

CREATE TABLE llm_call (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,                              -- UTC ISO-8601 Z (repository.iso)
    path TEXT NOT NULL CHECK (path IN ('fast', 'chat_cli', 'handoff', 'batch', 'dev', 'review', 'other')),
    agent TEXT,
    task_id INTEGER,
    execution_id INTEGER,
    conversation_id INTEGER,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_5m_tokens INTEGER,
    cache_write_1h_tokens INTEGER,
    web_searches INTEGER,
    cost_usd REAL,
    cost_kind TEXT NOT NULL CHECK (cost_kind IN ('real', 'notional')),
    latency_ms INTEGER,
    ttft_ms INTEGER,
    status TEXT NOT NULL DEFAULT 'ok',             -- ok | error | refusal | capped | backfill
    stop_reason TEXT,
    message_preview TEXT                           -- first 60 characters of his message (top turns)
);
CREATE INDEX llm_call_ts ON llm_call (ts);
CREATE INDEX llm_call_kind_ts ON llm_call (cost_kind, ts);
CREATE UNIQUE INDEX llm_call_notional_exec ON llm_call (execution_id)
    WHERE execution_id IS NOT NULL AND cost_kind = 'notional';

CREATE TABLE budget_state (
    month TEXT PRIMARY KEY,                        -- 'YYYY-MM' in his time zone
    alerted_80_at TEXT,
    reached_100_at TEXT
);

INSERT OR IGNORE INTO llm_call (ts, path, agent, task_id, execution_id, conversation_id, model,
                                cost_usd, cost_kind, latency_ms, status)
SELECT COALESCE(e.ended_at, e.leased_at),
       CASE
           WHEN t.kind = 'dev' THEN 'dev'
           WHEN t.kind = 'review' THEN 'review'
           WHEN t.kind = 'chat' AND t.lane = 'chat' THEN 'chat_cli'
           WHEN t.kind = 'chat' THEN 'batch'
           ELSE 'other'
       END,
       e.agent_id, e.task_id, e.execution_id, t.conversation_id, e.model,
       e.cost_usd, 'notional', e.duration_ms, 'backfill'
FROM execution e JOIN task t ON t.task_id = e.task_id
WHERE e.cost_usd IS NOT NULL AND COALESCE(e.ended_at, e.leased_at) >= '2026-10-26';
