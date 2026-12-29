"""Send reconciliation (task 0065 review, the design notes): a cheap tripwire, run by the
coordinator every 15 minutes from Coordinator.maintenance.

Every email harbor-mac sends burns its approval id in the helper's ledger first
(`<app>/run/harbor-mac/used-approvals/<id>`, content "<epoch> <payload hash>"). For each ledger
entry this checks that a real answer from the owner stands behind it:

- `ask-<n>` (chat): ask_request n has a send_hash equal to the ledger's hash, answer_choice
  'approve', answered_by 'telegram:<the owner's id>', and an `ask.answer` audit row with result
  'ok' and choice 'approve' from that same actor for entity 'ask:<n>'.
- 32-hex ids (email path): the engine_approval row with that id and the same payload hash, whose
  Ask row passes the same checks.

Anything else (no row, other hash, rejected, answered by someone else, no audit row) opens one
critical incident per id, which Pilot posts like every incident. The wording follows the action
(task 0071): "an email may have gone out" for mail, "a contact may have been added or changed" for a
contacts.add/update approval (ask_request.send_action), both when the id is unknown. Idempotent:
the incident event key is the approval id, so each id is reported once.

Honest limit: the ledger, agent.sqlite and the audit table belong to the same user as the
sessions (OPERATIONS 0.6), so a determined session could forge all of them. This catches mistakes
and naive misuse, not a deliberate attacker. Mail's Sent mailbox is NOT read here: the coordinator
never reads the Mail store (no Full Disk Access, OPERATIONS 14); the ledger is the helper's own
record of every send attempt. Formatted (HTML) sends (harbor-mac `mail send-html`, release 2) burn their
id in the same ledger and are always Bcc'd to owner@icloud.example, which leaves a trace outside it.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from agent_harbor import incidents
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.send_reconcile")

INTERVAL_S = 15 * 60
SERVICE = "harbor_mail_send"
CONTACTS_SERVICE = "harbor_contacts_write"

# Task 0071 (review fix 9): the same ledger also holds Contacts approvals (task 0067: contacts.add /
# contacts.update burn their ask-<n> id there too), so the incident says what actually happened.
# action -> (service, incident kind, title, what to check, audit operation)
_WORDING = {
    "mail": (
        SERVICE,
        "unapproved_send",
        "Agent Harbor: an email may have gone out without your approval",
        # release 2 review: formatted email goes out over iCloud SMTP (not through Mail), and every
        # such send is Bcc'd to owner@icloud.example, so that inbox is where to look for those
        f"Check Mail's Sent folder on the Mac mini and the {SETTINGS.mail_icloud} inbox (every formatted "
        "email is copied there) now",
        "mail.send.reconcile",
    ),
    "contacts": (
        CONTACTS_SERVICE,
        "unapproved_contact_change",
        "Agent Harbor: a contact may have been added or changed without your approval",
        "Check your recently changed contacts in Contacts now",
        "contacts.write.reconcile",
    ),
    "unknown": (
        SERVICE,
        "unapproved_send",
        "Agent Harbor: an email or a contact change may have gone through without your approval",
        f"Check Mail's Sent folder, the {SETTINGS.mail_icloud} inbox and your recently changed contacts "
        "on the Mac mini now",
        "mail.send.reconcile",
    ),
}
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
MAX_ENTRIES = 5000  # a ledger this large is itself suspicious; the newest are checked


def ledger_dir(cfg) -> Path:
    return Path(cfg.home) / "run" / "harbor-mac" / "used-approvals"


def _read_ledger(d: Path) -> list[tuple[str, str | None]]:
    """[(approval id, payload hash or None)] for every entry; never raises."""
    try:
        entries = [p for p in d.iterdir() if _ID.match(p.name)]
    except OSError:
        return []
    entries.sort(key=lambda p: p.name)
    out = []
    for p in entries[-MAX_ENTRIES:]:
        h = None
        try:
            parts = p.read_text(encoding="utf-8", errors="replace").split()
            if len(parts) >= 2 and _HASH.match(parts[1]):
                h = parts[1]
        except OSError:
            pass
        out.append((p.name, h))
    return out


def _answered_by_owner(db, ask_id: int, actor: str) -> bool:
    row = db.one(
        "SELECT answer_choice, answered_by FROM ask_request WHERE ask_id=?", (int(ask_id),)
    )
    if row is None or row["answer_choice"] != "approve" or row["answered_by"] != actor:
        return False
    audit = db.one(
        "SELECT 1 FROM audit_event WHERE operation='ask.answer' AND result='ok' AND actor=?"
        " AND entity=? AND json_extract(metadata, '$.choice')='approve' LIMIT 1",
        (actor, f"ask:{int(ask_id)}"),
    )
    return audit is not None


def action_of(db, approval_id: str) -> str:
    """'mail', 'contacts' or 'unknown' for a ledger id. 32-hex ids are the email path's; an ask-<n>
    id is what its ask_request.send_action says (NULL = mail.send, migration 0024)."""
    if not approval_id.startswith("ask-"):
        return "mail"
    n = approval_id[4:]
    if not n.isdigit():
        return "unknown"
    row = db.one("SELECT send_hash, send_action FROM ask_request WHERE ask_id=?", (int(n),))
    if row is None or not row["send_hash"]:
        return "unknown"
    return "contacts" if (row["send_action"] or "").startswith("contacts.") else "mail"


def problem(db, approval_id: str, ledger_hash: str | None, actor: str) -> str | None:
    """None when a real approval from the owner stands behind this send, else why not."""
    if approval_id.startswith("ask-"):
        n = approval_id[4:]
        if not n.isdigit():
            return "unknown approval id"
        row = db.one("SELECT send_hash FROM ask_request WHERE ask_id=?", (int(n),))
        if row is None or not row["send_hash"]:
            return "no chat approval with this id"
        if ledger_hash is None or ledger_hash != row["send_hash"]:
            return "the sent message is not the approved one (hash differs)"
        return None if _answered_by_owner(db, int(n), actor) else "no Approve from Owner on record"
    row = db.one(
        "SELECT payload_hash, ask_id FROM engine_approval WHERE approval_id=?", (approval_id,)
    )
    if row is None:
        return "no approval with this id"
    if ledger_hash is None or ledger_hash != row["payload_hash"]:
        return "the sent message is not the approved one (hash differs)"
    if row["ask_id"] is None or not _answered_by_owner(db, row["ask_id"], actor):
        return "no Approve from Owner on record"
    return None


def check(db, cfg, ledger: Path | None = None) -> list[tuple[str, str]]:
    """[(approval id, reason)] for every ledger entry without a real approval; opens one critical
    incident per id (idempotent)."""
    actor = f"telegram:{int(cfg.authorized_user_id)}"
    bad = []
    for aid, h in _read_ledger(ledger or ledger_dir(cfg)):
        why = problem(db, aid, h, actor)
        if why is None:
            continue
        bad.append((aid, why))
        action = action_of(db, aid)
        service, kind, title, check_what, operation = _WORDING[action]
        what = "change" if action == "contacts" else "send"
        new = incidents.record_event(
            db,
            incidents.harbor_event(
                service,
                kind,
                "critical",
                title,
                f"harbor-mac's approval ledger has a {what} with approval {aid}, but {why}. {check_what} "
                "(the design notes, 13.5).",
                f"{service}:unapproved:{aid}",
            ),
        )
        if new is not None:  # first time this id is reported
            db.audit(
                "coordinator", operation, "unapproved", entity=f"approval:{aid}",
                metadata={"reason": why, "action": action},
            )
    if bad:
        log.error("send reconciliation: %d send(s) without a matching approval: %s", len(bad),
                  json.dumps([a for a, _ in bad]))
    return bad
