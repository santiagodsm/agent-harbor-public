-- 2026-10-27 backlog build W22 (task 0056): corrections become rules (the design notes,
-- NIGHT_PLAN section 7 Q5 and Q6), and the weekly review record (PA decision 6, 1.4).
-- Additive only: two new tables, no change to existing ones.
--
-- Q5 (binding): ONE `rule` table in agent.sqlite with a `domain` column and one `/rules` command.
--   engine  mail and matter preferences (deterministic ignore filters before triage, the rest is
--           listed in the triage prompt as standing preferences; never widens the executor policy)
--   files   filing rules for harbor-files (read by harbor-files read-only, agent_harbor.files.rules)
--   alerts  Q6: the domain exists, nothing executes it yet (design only, PA 4.5)
-- caller / scope / owner as on every engine table (PA 2.7), so the family phase reuses the schema.
CREATE TABLE rule (
    rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,                     -- the bot instance ('shelly')
    scope TEXT NOT NULL,                      -- whose data ('personal:owner')
    owner TEXT NOT NULL,                      -- the person ('owner')
    domain TEXT NOT NULL CHECK (domain IN ('engine', 'files', 'alerts')),
    condition TEXT NOT NULL,                  -- JSON, keys per domain (engine/rules.py validates)
    effect TEXT NOT NULL,                     -- JSON, keys per domain
    plain TEXT NOT NULL,                      -- the rule in one plain line, as shown to the owner
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removed')),
    creator TEXT NOT NULL,                    -- 'owner' or the agent ('shelly')
    origin TEXT NOT NULL,                     -- command | words | chat | handoff | job:<n> | button | spool
    created_from TEXT NOT NULL DEFAULT '{}',  -- JSON: the source (file id, message, task)
    request_id TEXT UNIQUE,                   -- an [Always] request id: loading it twice makes one rule
    hits INTEGER NOT NULL DEFAULT 0,
    last_hit_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    removed_at TEXT
);
-- harbor-files' lookup and the mail lease read active rules of one domain
CREATE INDEX rule_domain ON rule (domain, status);
CREATE INDEX rule_scope ON rule (scope, status, created_at);

-- One row per scope and ISO week the Sunday review was considered (items = 0: nothing sent).
-- Unique per week: a restart never sends a second review.
CREATE TABLE engine_review (
    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    week TEXT NOT NULL,                       -- ISO week of the Sunday, e.g. '2026-W44'
    items INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT NOT NULL,
    UNIQUE (scope, week)
);
