-- Agent Harbor evidence schema in <HARBOR_DATA_DIR>/agent.sqlite.
-- Applied idempotently by harbor-merge on every start (CREATE ... IF NOT EXISTS only).
-- Agent identities stored here are gateway identities (SSH key -> harbor-shell), validated
-- against gateway.sqlite before insertion; never free text from a model.

CREATE TABLE IF NOT EXISTS change_request (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    author_agent TEXT NOT NULL,
    task_id TEXT,
    created_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'merged', 'abandoned'))
);
CREATE INDEX IF NOT EXISTS change_request_branch ON change_request (repo, branch, state);
-- at most one open change per branch
CREATE UNIQUE INDEX IF NOT EXISTS change_request_one_open
    ON change_request (repo, branch) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS review (
    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id INTEGER NOT NULL REFERENCES change_request (change_id),
    sha TEXT NOT NULL,
    reviewer_agent TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('approve', 'request_changes')),
    findings TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS review_change_sha ON review (change_id, sha);

CREATE TABLE IF NOT EXISTS test_run (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id INTEGER NOT NULL REFERENCES change_request (change_id),
    sha TEXT NOT NULL,
    agent TEXT NOT NULL,
    command TEXT NOT NULL,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    output_hash TEXT,
    created_at TEXT NOT NULL,
    -- counts parsed from the test summary (NULL: unknown); evidence only, `passed` decides.
    -- Older databases get these columns from harbor-merge's open_agent_db (TEST_RUN_COLUMNS).
    passed_count INTEGER,
    failed_count INTEGER,
    skipped_count INTEGER
);
CREATE INDEX IF NOT EXISTS test_run_change_sha ON test_run (change_id, sha);

CREATE TABLE IF NOT EXISTS approval (
    approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id INTEGER NOT NULL REFERENCES change_request (change_id),
    sha TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('approve', 'deny')),
    consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS approval_change_sha ON approval (change_id, sha);

CREATE TABLE IF NOT EXISTS merge_record (
    change_id INTEGER PRIMARY KEY REFERENCES change_request (change_id),
    repo TEXT NOT NULL,
    sha TEXT NOT NULL,
    previous_main TEXT NOT NULL,
    merged_at TEXT NOT NULL,
    reviewer_agent TEXT NOT NULL,            -- the reviewing gateway identity, or the owner
    author_agent TEXT NOT NULL,              -- (telegram:<id>) when evidence = 'owner_override'
    evidence TEXT                            -- 'agent_review' | 'owner_override' (NULL: before 2026-10-27)
);

-- 2026-10-27: the owner approved a change himself without an agent review ("Approve without
-- review" on the waiting notice, confirmed in a second step). Kept apart from `review` so an
-- owner override can never be mistaken for an agent review. Bound to the exact sha and action
-- hash, single use, expiring; decided_by must be an allowed human approver (approvers.json).
-- It replaces the review + reviewer test run AND the high-risk approval for that one sha.
CREATE TABLE IF NOT EXISTS owner_approval (
    owner_approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id INTEGER NOT NULL REFERENCES change_request (change_id),
    sha TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS owner_approval_change_sha ON owner_approval (change_id, sha);

-- every harbor-merge decision (merges and evidence writes, allowed or denied)
CREATE TABLE IF NOT EXISTS merge_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    action TEXT NOT NULL,
    repo TEXT,
    branch TEXT,
    sha TEXT,
    change_id INTEGER,
    decision TEXT NOT NULL,
    reason TEXT
);
