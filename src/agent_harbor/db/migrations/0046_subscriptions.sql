-- task 0099 (N0 foundation), owner S3 (0114): subscriptions from receipts (handoff 2026-10-29
-- section 5 item 5 S3; v0.7 "Receipt-based subscription monitoring"). Additive; empty until S3
-- ships. All allowlisted mail accounts, 13 months back then a cursor. No mail text is stored:
-- evidence rows are Message-IDs plus the extracted numbers. No cancellation automation.

CREATE TABLE subscription_candidate (
    candidate_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    merchant TEXT NOT NULL,                    -- normalised key ('netflix')
    merchant_display TEXT NOT NULL,            -- 'Netflix'
    account TEXT NOT NULL DEFAULT '',          -- mail account it was seen in
    plan TEXT,
    amount REAL,
    currency TEXT,
    interval TEXT NOT NULL DEFAULT 'unknown' CHECK (interval IN ('weekly','monthly','quarterly','annual',
        'unknown')),
    kind TEXT NOT NULL DEFAULT 'unknown' CHECK (kind IN ('subscription','trial','one_time','installment',
        'refund','duplicate','unknown')),
    duplicate_of INTEGER REFERENCES subscription_candidate (candidate_id),
    trial_ends_at TEXT,
    last_charge_at TEXT,
    next_renewal_at TEXT,
    confidence REAL NOT NULL DEFAULT 0,        -- 0..1
    status TEXT NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate','asking','confirmed',
        'rejected','cancel_requested','ended')),
    ask_id INTEGER,                            -- the batch Ask card for uncertain candidates
    renewal_signal_for TEXT,                   -- next_renewal_at the renewal signal was made for
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX subscription_candidate_scope ON subscription_candidate (person, scope, status, next_renewal_at);
CREATE INDEX subscription_candidate_merchant ON subscription_candidate (person, scope, merchant);

CREATE TABLE subscription_evidence (
    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER REFERENCES subscription_candidate (candidate_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'mail' CHECK (source IN ('mail','manual')),
    account TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL,                  -- Message-ID header (evidence ref)
    received_at TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('charge','receipt','trial_start','renewal_notice','price_change',
        'refund','cancellation','other')),
    amount REAL,
    currency TEXT,
    detail TEXT NOT NULL DEFAULT '{}',         -- JSON numbers and dates only (no mail text)
    created_at TEXT NOT NULL,
    UNIQUE (person, scope, message_id, kind)
);
CREATE INDEX subscription_evidence_candidate ON subscription_evidence (candidate_id);

CREATE TABLE subscription_cursor (
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    account TEXT NOT NULL,
    backfill_from TEXT,
    backfill_done_at TEXT,
    last_received_at TEXT,
    last_rowid INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (person, scope, account)
);
