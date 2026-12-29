-- task 0132 (WP3, chat experience design 3.5, 3.6; NIGHT_HANDOFF_2026-11-15 3.6b): card binding,
-- reminders of closed matters, and the calendar/reminder upsert records. All additive: code older
-- than 0132 ignores the new columns and tables (its inserts work: the new columns are nullable).
--
-- 1. outbound_message.subject_kind / subject_id: what a card is about (matter, incident, signal,
--    school ...), so a reply to it, or a short "Pagado" right after it, binds to that subject and
--    never to another one. Backfilled from the `kind` prefixes; new rows get it from
--    Database.enqueue_outbound (derived from kind, or passed explicitly).
-- 2. Data fix (3.6): pending `reminder` rows of matters already done/dropped AND due within 30 days
--    are cancelled, and active wake jobs of such matters too; one audit row each. Reminders due later
--    are KEPT (orchestrator decision 2026-11-15, task 0138: a paid bill's next-year renewal
--    is a separate thing); each kept one gets a `reminder.keep`
--    audit row so the morning message can ask the owner about it.
-- 3. mac_item: one row per calendar event / reminder Harbor wrote or found already there, by stable
--    key (matter/12, item/<source>, school/<record key> ...): what the upsert updated, and which
--    item a matter or source owns. owner 'owner' = his own item, linked, never touched.
-- 4. mac_duplicate: duplicate sets of Harbor's own events/reminders found by the scan
--    (calendar_dedup.scan), listed in the digest with one [Merge] button.
--
-- Rollback (before going back to code older than 0132; never leave the database at a schema the
-- code does not know). The cancelled reminders stay cancelled (their audit rows say which). With the
-- coordinator stopped:
--     DROP INDEX IF EXISTS outbound_subject;
--     DROP INDEX IF EXISTS outbound_telegram;
--     ALTER TABLE outbound_message DROP COLUMN subject_kind;
--     ALTER TABLE outbound_message DROP COLUMN subject_id;
--     DROP TABLE IF EXISTS mac_duplicate;
--     DROP TABLE IF EXISTS mac_item;
--     DELETE FROM schema_migration WHERE version=53;
-- End of rollback.

ALTER TABLE outbound_message ADD COLUMN subject_kind TEXT;
ALTER TABLE outbound_message ADD COLUMN subject_id TEXT;

UPDATE outbound_message SET
    subject_kind = CASE substr(kind, 1, instr(kind, ':') - 1)
        WHEN 'matter' THEN 'matter'
        WHEN 'incident' THEN 'incident'
        WHEN 'attention' THEN 'signal'
        WHEN 'school' THEN 'school'
    END,
    subject_id = substr(kind, instr(kind, ':') + 1)
WHERE instr(kind, ':') > 1
  AND substr(kind, 1, instr(kind, ':') - 1) IN ('matter', 'incident', 'attention', 'school')
  AND substr(kind, instr(kind, ':') + 1) GLOB '[0-9]*'
  AND NOT substr(kind, instr(kind, ':') + 1) GLOB '*[^0-9]*';

CREATE INDEX outbound_subject ON outbound_message (chat_id, subject_kind, created_at)
    WHERE subject_kind IS NOT NULL;
CREATE INDEX outbound_telegram ON outbound_message (chat_id, telegram_message_id);

-- 2. data fix: audit first (it names the rows), then the change. Only reminders due within 30 days
-- (stale nags of a closed matter); later ones (a next renewal) are kept and audited as kept.
INSERT INTO audit_event (ts, actor, operation, entity, result, metadata)
SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'migration:0053', 'reminder.cancel', 'reminder:' || r.reminder_id,
       'ok', json_object('reason', 'matter closed', 'matter_id', r.matter_id, 'matter_state', m.state)
FROM reminder r JOIN matter m ON m.matter_id = r.matter_id
WHERE r.state = 'pending' AND m.state IN ('done', 'dropped')
  AND r.due_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '+30 days');

INSERT INTO audit_event (ts, actor, operation, entity, result, metadata)
SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'migration:0053', 'reminder.keep', 'reminder:' || r.reminder_id,
       'ok', json_object('reason', 'matter closed; due later than 30 days (a renewal?): ask the owner',
                         'matter_id', r.matter_id, 'matter_state', m.state, 'due_at', r.due_at)
FROM reminder r JOIN matter m ON m.matter_id = r.matter_id
WHERE r.state = 'pending' AND m.state IN ('done', 'dropped')
  AND r.due_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '+30 days');

UPDATE reminder SET state = 'cancelled'
WHERE state = 'pending'
  AND due_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '+30 days')
  AND matter_id IN (SELECT matter_id FROM matter WHERE state IN ('done', 'dropped'));

INSERT INTO audit_event (ts, actor, operation, entity, result, metadata)
SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'migration:0053', 'job.cancel', 'job:' || j.job_id,
       'ok', json_object('reason', 'matter closed', 'matter_id', j.matter_id)
FROM job j JOIN matter m ON m.matter_id = j.matter_id
WHERE j.kind = 'wake' AND j.status IN ('active', 'paused', 'failing') AND m.state IN ('done', 'dropped');

UPDATE job SET status = 'cancelled', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE kind = 'wake' AND status IN ('active', 'paused', 'failing')
  AND matter_id IN (SELECT matter_id FROM matter WHERE state IN ('done', 'dropped'));

-- 3. upsert records
CREATE TABLE mac_item (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('event', 'reminder')),
    target TEXT NOT NULL,                     -- role or list slug (default, family, super ...)
    stable_key TEXT NOT NULL,                 -- matter/12 | item/<source> | school/<key> | action/<key>
    external_id TEXT NOT NULL,                -- EventKit id
    url TEXT,                                 -- harbor://action/<key> of Harbor's own item
    owner TEXT NOT NULL DEFAULT 'harbor' CHECK (owner IN ('harbor', 'owner')),
    title TEXT NOT NULL DEFAULT '',
    day TEXT,                                 -- YYYY-MM-DD (start or due)
    matter_id INTEGER,
    action_id INTEGER,                        -- engine_action that wrote/found it (NULL: school rows)
    source TEXT NOT NULL DEFAULT '',          -- engine | school | list_routing | chat
    last_upsert TEXT NOT NULL DEFAULT 'created'
        CHECK (last_upsert IN ('created', 'updated', 'unchanged', 'linked')),
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'merged', 'removed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (kind, external_id, stable_key)
);
CREATE INDEX mac_item_key ON mac_item (scope, kind, stable_key);
CREATE INDEX mac_item_matter ON mac_item (matter_id);

-- 4. duplicate sets for the digest
CREATE TABLE mac_duplicate (
    dup_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('event', 'reminder')),
    day TEXT NOT NULL,
    fingerprint TEXT NOT NULL UNIQUE,         -- sha256 of the sorted member refs
    members TEXT NOT NULL,                    -- JSON [{ref, title, external_id, key, type, target, detail}]
    keep_ref TEXT NOT NULL,                   -- the member kept by [Merge] (newest with most detail)
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'merging', 'merged', 'dismissed', 'failed')),
    task_id INTEGER,                          -- the worker task that removed the extras
    result TEXT,                              -- JSON per removed member
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX mac_duplicate_state ON mac_duplicate (scope, state);
