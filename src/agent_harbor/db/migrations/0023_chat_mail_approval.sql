-- Task 0065 (2026-10-28): Shelly sends email from a chat session, with the owner's approval.
-- Additive: two nullable columns on ask_request and the harbor_mac_approval view rebuilt with a
-- second branch. Rollback: older code never sets the columns and reads the view only by engine
-- approval ids (32 hex), which the first branch still returns unchanged.
--
-- ask_request (0015) gains:
--   send_hash     harbor-mac's payload hash (OPERATIONS 13.2) of the exact email in the approval's
--                 action.mail, computed by the coordinator when it parks the question. NULL for
--                 every other question (including the email path's own send approvals, which live
--                 in engine_approval).
--   send_used_at  set when the resumed run that carried the approval has reported (ok or failed),
--                 or when the task ends any other way (cancelled, stopped, failed, completed; the
--                 trigger below): the approval is good for that one run only. The helper also
--                 burns the id in its own ledger before sending.
ALTER TABLE ask_request ADD COLUMN send_hash TEXT;
ALTER TABLE ask_request ADD COLUMN send_used_at TEXT;

-- The contract `harbor-mac mail send` reads, read-only (OPERATIONS 13.2):
--   SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval WHERE approval_id = ?
-- Branch 1 (unchanged from 0019): the email path's approvals (engine_approval + its Ask row).
-- Branch 2 (new): chat approvals, approval id 'ask-<ask_id>'. 'approved' only when the owner pressed
-- Approve on that exact question (AskDesk.answer checks his user id, the payload hash, single use
-- and expiry); expires_at (epoch seconds) is 45 minutes after his answer.
DROP VIEW harbor_mac_approval;
CREATE VIEW harbor_mac_approval AS
SELECT
    e.approval_id AS approval_id,
    e.action AS action,
    e.payload_hash AS payload_hash,
    CASE
        WHEN a.ask_id IS NULL THEN 'pending'
        WHEN a.kind = 'approval' AND a.answer_choice = 'approve'
             AND a.status IN ('answered', 'resumed') THEN 'approved'
        WHEN a.answer_choice = 'reject' THEN 'rejected'
        WHEN a.status IN ('expired', 'cancelled') THEN a.status
        ELSE 'pending'
    END AS decision,
    e.expires_at AS expires_at,
    e.used_at AS used_at
FROM engine_approval e
LEFT JOIN ask_request a ON a.ask_id = e.ask_id AND a.task_id = e.task_id
UNION ALL
SELECT
    'ask-' || a.ask_id AS approval_id,
    'mail.send' AS action,
    a.send_hash AS payload_hash,
    CASE
        WHEN a.kind = 'approval' AND a.answer_choice = 'approve'
             AND a.status IN ('answered', 'resumed') THEN 'approved'
        WHEN a.answer_choice = 'reject' THEN 'rejected'
        WHEN a.status IN ('expired', 'cancelled') THEN a.status
        ELSE 'pending'
    END AS decision,
    -- 45 min after the owner answered (ask.SEND_APPROVAL_TTL_S); before an answer, the question's expiry
    CASE
        WHEN a.answered_at IS NOT NULL THEN CAST(strftime('%s', a.answered_at) AS INTEGER) + 2700
        ELSE CAST(strftime('%s', a.expires_at) AS INTEGER)
    END AS expires_at,
    a.send_used_at AS used_at
FROM ask_request a
WHERE a.send_hash IS NOT NULL;

-- Any end of the task burns its unused chat send approvals, whatever path ended it (/stop, the
-- Stop button, expiry, a failed or completed run). Engine approvals (send_hash NULL) untouched.
CREATE TRIGGER ask_send_used_on_task_end
AFTER UPDATE OF status ON task
WHEN NEW.status IN ('cancelled', 'failed', 'completed')
BEGIN
    UPDATE ask_request SET send_used_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
    WHERE task_id = NEW.task_id AND send_hash IS NOT NULL AND send_used_at IS NULL;
END;
