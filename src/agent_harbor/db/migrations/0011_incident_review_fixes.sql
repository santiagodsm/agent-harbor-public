-- 2026-10-27 review fixes for task 0015 (incidents).
-- followup_critical: the pending follow-up text includes a critical escalation (e.g. "Claude could
-- NOT fix X"); deliver() copies it into incident_followup with the outbound row it enqueued.
ALTER TABLE incident ADD COLUMN followup_critical INTEGER NOT NULL DEFAULT 0;
-- fix_task_id: the chat task started by "Ask Shelly to fix"; a second tap while it is still open
-- does not start another one.
ALTER TABLE incident ADD COLUMN fix_task_id INTEGER;

-- One row per follow-up message posted about an incident. A critical one that Telegram has not
-- delivered after the fallback delay gets one Pushover (pushover_at), once per follow-up.
CREATE TABLE incident_followup (
    outbound_id INTEGER PRIMARY KEY,         -- outbound_message.id of the follow-up
    incident_id INTEGER NOT NULL REFERENCES incident (incident_id),
    critical INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,                     -- the event title that caused it (Pushover title)
    created_at TEXT NOT NULL,
    pushover_at TEXT,
    pushover_result TEXT
);
CREATE INDEX incident_followup_due ON incident_followup (critical, pushover_at);
