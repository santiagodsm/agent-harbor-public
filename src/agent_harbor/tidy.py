"""Shelly tidies up after herself (task 0141, 2026-11-16).

The digest reports what the agents did; it asks the owner only for a real decision or a password.

Hook `tidy` (awareness/hooks.py, every 900 s, switch `self_tidy`, missing = on). Plain code on the
coordinator (CLAUDE.md Rule 1): model work is queued as worker tasks.

1. Duplicates (calendar_dedup.auto_queue): every new set of Harbor's own events/reminders goes to
   one confirming merge task (live read, Sonnet confirm, keep the richest, fold details, [Undo]).
2. Past items (close_past): open action-tracker items whose date has passed close themselves:
   event-type or informational ones (no school, a test, a party, a deadline) the day after their
   date; a money obligation (a bill, a payment) is shown once as overdue and closes 3 days after
   its date. Nothing older than NAG_DAYS is shown as overdue (action_tracker.summary_items).
3. Incidents (incidents_to_shelly): an open incident with nothing new for 6 h and not verified
   fixed is handed to Shelly once (the same task as "Ask Shelly to fix"), in day hours only. She
   closes it herself with evidence, or answers with one line when it truly needs the owner.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.tidy")

SWITCH = "self_tidy"
PERSON = "owner"
SCOPE = "personal:owner"
NAG_DAYS = 3  # nothing older than this is ever shown as overdue
DAY_HOURS = (8, 21)  # incidents go to Shelly only in these local hours (her reply is a message)
INCIDENT_QUIET_S = 6 * 3600

# a real money obligation: a bill or a payment still to make (EN/ES), never an event or a note
MONEY = re.compile(
    r"\b(pay|pagar|pago|payment|bill|factura|recibo|invoice|tuition|colegiatura|cuota|fee|deposit|"
    r"dep[oó]sito|renew|renovaci[oó]n|subscription|suscripci[oó]n|cargo|charge|balance|saldo|due|"
    r"vence|vencimiento|tarjeta|card|loan|pr[eé]stamo|rent|renta|mortgage|hipoteca|tax|impuesto|"
    r"premium|prima|seguro|insurance)\b"
    r"|[$€]\s?\d|\b\d+(?:[.,]\d+)?\s?(usd|mxn|eur|dollars|pesos)\b",
    re.IGNORECASE,
)


def is_money(title: str, next_step: str = "", origin: str = "") -> bool:
    """A bill or payment (shown once as overdue), not an event or information."""
    if origin == "subscriptions":
        return True
    return bool(MONEY.search(f"{title or ''} {next_step or ''}"))


def _today(now: datetime, tz: str):
    try:
        return now.astimezone(ZoneInfo(tz)).date()
    except Exception:  # noqa: BLE001
        return now.date()


def close_past(db, now: datetime, tz: str = SETTINGS.timezone) -> list[int]:
    """Close open action items whose date has passed (see the module docstring). Returns the ids.
    Status `cancelled` with the note 'date passed' (never `completed`: nothing was confirmed)."""
    from agent_harbor import action_tracker as AT

    today = _today(now, tz)
    closed: list[int] = []
    # review 0141: only captured items (draft). Waiting for his OK or in progress: never closed
    # here; money items are never closed either (only hidden from the digest after NAG_DAYS).
    rows = db.query(
        "SELECT item_id, person, scope, title, next_step, origin, due_at, due_tz, status FROM action_item"
        " WHERE status='draft' AND due_at IS NOT NULL AND due_at <> ''",
    )
    for r in rows:
        try:
            due = datetime.fromisoformat(str(r["due_at"]).replace("Z", "+00:00"))
            day = due.date() if len(str(r["due_at"])) == 10 else _today(due, r["due_tz"] or tz)
        except ValueError:
            continue
        if is_money(r["title"], r["next_step"] or "", r["origin"] or ""):
            continue  # a bill may still be unpaid: shown as overdue up to NAG_DAYS, never closed here
        if (today - day).days < 1:
            continue
        why = "date passed"
        res = AT.set_status(
            db,
            r["person"],
            r["scope"],
            int(r["item_id"]),
            "cancelled",
            actor="agent:shelly",
            detail={"note": why},
        )
        if getattr(res, "ok", False):
            closed.append(int(r["item_id"]))
    if closed:
        db.audit("agent:shelly", "action.close_past", "ok", metadata={"items": closed[:50]})
    return closed


FIX_AUTO_INSTRUCTION = (
    "Nobody pressed a button: this incident has been open for hours and fixing it is your job, not "
    "Owner's. Diagnose the root cause on this Mac mini, apply the smallest safe fix (cleanup of "
    "old rollback copies included, if the alert asks for it and nothing was rolled back since), "
    "re-run the check yourself, and close the incident with incident_close and your evidence. "
    "Reply in ONE short line: 'Fixed: <what you did>'. Only if it truly needs him (a password, a "
    "physical step, a decision only he can make) reply 'Needs you: <the one thing>'. Never ask him to "
    "run commands you can run."
)


def incidents_to_shelly(co, now: datetime, tz: str = SETTINGS.timezone) -> list[int]:
    """Hand each stale, unverified open incident to Shelly once (incident.fix_task_id)."""
    from agent_harbor import incidents, quiet

    loc = now.astimezone(ZoneInfo(tz)) if tz else now
    if not (DAY_HOURS[0] <= loc.hour < DAY_HOURS[1]):
        return []
    db = co.db
    _fixed, other = quiet.open_split(db, now)
    chat = int(co.cfg.authorized_user_id)
    row = db.topic_by_key(chat, incidents.TOPIC_KEY)
    thread = row["message_thread_id"] if row is not None else None
    started = []
    for inc in other:
        last = quiet._parse(inc["last_seen"])
        if last is None or (now - last).total_seconds() < INCIDENT_QUIET_S or inc["fix_task_id"] is not None:
            continue
        if inc["severity"] == "critical":
            continue  # a broken service is posted as before; closing needs his OK anyway
        iid = int(inc["incident_id"])
        tid = co.submit_chat(
            chat,
            thread,
            f"Shelly, incident #{iid} ({quiet.label(inc['service'])}) is still open: please fix it.",
            None,
            None,
            preamble=incidents.incident_preamble(inc, FIX_AUTO_INSTRUCTION),
        )
        if tid is None:
            continue
        with db.tx() as c:
            c.execute("UPDATE incident SET fix_task_id=? WHERE incident_id=?", (tid, iid))
        db.audit("agent:shelly", "incident.auto_fix", "ok", entity=f"incident:{iid}", metadata={"task": tid})
        started.append(iid)
        break  # one per tick: never a burst of messages
    return started


def tick(co, now) -> None:
    """Hook `tidy` (every 900 s, switch self_tidy). Each step on its own: one failing never stops the
    others."""
    from agent_harbor.awareness import attention as A

    try:
        tz = A.tz_for(co.db, PERSON, SCOPE, co.cfg)
    except Exception:  # noqa: BLE001
        tz = SETTINGS.timezone
    try:
        from agent_harbor import calendar_dedup as CD

        if CD.auto_on():
            CD.auto_queue(co, SCOPE, now)
    except Exception:  # noqa: BLE001
        log.exception("tidy: duplicate merge step failed")
    try:
        close_past(co.db, now, tz)
    except Exception:  # noqa: BLE001
        log.exception("tidy: close past items failed")
    try:
        incidents_to_shelly(co, now, tz)
    except Exception:  # noqa: BLE001
        log.exception("tidy: incidents step failed")


CLOSED_WINDOW_S = 26 * 3600


def system_items(c, person: str, scope: str, now, tz: str) -> list[dict]:
    """quiet System-section provider `tidy`: one line for the past items closed since the last day
    ("Closed 3 past items (dates passed): ..."). A report, never a request."""
    from agent_harbor.db.repository import iso

    try:
        rows = (c.query if hasattr(c, "query") else lambda q, a: c.execute(q, a).fetchall())(
            "SELECT i.title FROM action_event e JOIN action_item i ON i.item_id = e.item_id"
            " WHERE e.actor='agent:shelly' AND e.to_status='cancelled' AND e.scope=? AND e.created_at>=?"
            " ORDER BY e.event_id",
            (scope, iso(now - timedelta(seconds=CLOSED_WINDOW_S))),
        )
    except Exception:  # noqa: BLE001 - an older schema: nothing to say
        return []
    if not rows:
        return []
    names = "; ".join(" ".join(str(r[0] or "").split())[:40] for r in rows[:3])
    more = f" and {len(rows) - 3} more" if len(rows) > 3 else ""
    n = len(rows)
    return [
        {
            "ref": "tidy:closed",
            "text": f"Closed {n} past item{'s' if n != 1 else ''} (dates passed): {names}{more}",
        }
    ]
