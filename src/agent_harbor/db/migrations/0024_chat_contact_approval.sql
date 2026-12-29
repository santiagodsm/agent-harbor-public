-- Task 0067 (2026-10-28): Shelly adds or edits the owner's Contacts from a chat, with his approval
-- of each exact change (never a delete). Additive: one nullable column on ask_request and the
-- harbor_mac_approval view rebuilt so a chat approval carries its own action.
--
-- ask_request gains:
--   send_action  the helper action the chat approval is for: 'mail.send' (task 0065),
--                'contacts.add' or 'contacts.update'. NULL on rows written before this migration
--                (all of them email approvals, read as 'mail.send').
-- send_hash (0023) holds harbor-mac's payload hash of the exact change for either kind.
--
-- Rollback: older code never sets send_action and its view (0023) labels every chat approval
-- 'mail.send'; a contacts row then reads as a mail approval whose hash no email can match, so it
-- cannot send anything, and the older helper has no contacts commands.
ALTER TABLE ask_request ADD COLUMN send_action TEXT;

-- The contract the helper reads, read-only (OPERATIONS 13.2, 13.5):
--   SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval WHERE approval_id = ?
-- Branch 1 unchanged (the email path's engine approvals). Branch 2: chat approvals 'ask-<ask_id>'
-- with action = send_action (default 'mail.send'). Everything else as 0023 left it (session release
-- 0068: 0067 was written on an earlier 0023): expires_at 45 minutes after the owner's answer, and the
-- trigger ask_send_used_on_task_end (0023, on table task, not touched here) still burns them.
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
    COALESCE(a.send_action, 'mail.send') AS action,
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
