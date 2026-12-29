-- task 0099 (N0 foundation), owner S4 (0115): the Family Action Tracker (handoff 2026-10-29
-- section 5 item 5 S4). Additive; empty until S4 ships. `owner` keeps the engine meaning (the
-- human owner of the scope); the tracker's own "owner" of an item is `item_owner`. "Approved" is
-- never "complete": status moves to 'completed' only after reconciliation with the external
-- system. Linked from S1-S3 and from item 1's parked requests through (origin, origin_ref).

CREATE TABLE action_item (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    requester TEXT NOT NULL,                   -- who asked ('owner', an agent, 'school:maya')
    item_owner TEXT NOT NULL,                  -- who is responsible
    assignee TEXT,                             -- who does it (person or agent)
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    due_at TEXT,
    due_tz TEXT,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','running','waiting_for_approval',
        'reconciling','completed','rejected','cancelled')),
    evidence TEXT NOT NULL DEFAULT '[]',       -- JSON refs
    approval_refs TEXT NOT NULL DEFAULT '[]',  -- JSON: 'ask-<n>', engine approval ids
    external_ids TEXT NOT NULL DEFAULT '{}',   -- JSON: reminder / event / message ids once done
    next_step TEXT NOT NULL DEFAULT '',
    source_refs TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL CHECK (origin IN ('chat','school','travel','subscriptions','failure','mail',
        'texts','manual')),
    origin_ref TEXT,                           -- 'school_brief:3', 'run_failure:12', 'trip:4'
    matter_id INTEGER,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX action_item_scope ON action_item (person, scope, status, due_at);
CREATE UNIQUE INDEX action_item_origin ON action_item (person, scope, origin, origin_ref) WHERE origin_ref IS NOT NULL;

CREATE TABLE action_event (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES action_item (item_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('created','status','note','approval','reconcile','due','linked',
        'assigned')),
    from_status TEXT,
    to_status TEXT,
    actor TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX action_event_item ON action_event (item_id, event_id);
