-- task 0077 (P1 foundation), owner A7 (0083): the attention policy's signals and learned weights
-- (the design notes). P1 ships the write side (awareness/attention.submit); A7 adds the
-- decision and delivery. Additive only.

CREATE TABLE signal (
    signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    source TEXT NOT NULL,                      -- mail | calendar | tracker | matter | reminders | web | alert | job
    category TEXT NOT NULL,                    -- e.g. mail:bill, calendar:moved, tracker:nudge
    ref TEXT NOT NULL,                         -- seen_item / event / tracker / matter id
    title TEXT NOT NULL,                       -- one line
    why TEXT NOT NULL DEFAULT '',
    urgency TEXT NOT NULL CHECK (urgency IN ('now','today','week','fyi')),
    due_at TEXT,
    decision TEXT CHECK (decision IN ('push','brief','weekly','silent','drop')),
    decided_by TEXT,                           -- 'instruction:<id>' | 'policy:<step>' | 'feedback'
    state TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new','sent','folded','dropped')),
    message_id INTEGER,                        -- the Telegram message, for feedback buttons
    feedback TEXT CHECK (feedback IN ('useful','not_for_me','wrong')),
    dedupe_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    UNIQUE (person, dedupe_key)
);
CREATE INDEX signal_state ON signal (person, scope, state, urgency);

-- Learned from feedback, per category. `scope` added to the design's key (P1 rule: person + scope
-- on every table), so a family scope never shifts his personal weights.
CREATE TABLE attention_weight (
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    category TEXT NOT NULL,
    useful INTEGER NOT NULL DEFAULT 0,
    not_for_me INTEGER NOT NULL DEFAULT 0,
    level_shift INTEGER NOT NULL DEFAULT 0 CHECK (level_shift BETWEEN -2 AND 1),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (person, scope, category)
);
