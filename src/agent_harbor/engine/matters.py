"""Matters: the unit of follow-through (the design notes, 1.4, 2.2, 7, decision 16).

Caller-neutral (PA 2.7): no Telegram objects here. The Telegram side (cards, buttons, commands,
the digest message) is `agent_harbor.gateway.matters_topic`; the engine tool (W14) and the email
path (W15) call this module directly. Plain SQL through the coordinator's single-writer
`Database`; no processes, no network, no model (CLAUDE.md Rule 1).

The public API (documented for W14/W15 in the design notes):

    m = Matters(db)
    ch = m.open(PERSONAL, title=..., next_action=..., next_action_at=<aware datetime>,
                actor="shelly", origin="triage", due_at=..., kind="insurance")
    m.update(ch.matter_id, actor=..., origin=..., state="waiting_on_other", next_action_at=...)
    m.done(id, ...), m.drop(id, ...), m.snooze(id, until, ...), m.reopen(id, ...)
    m.add_event(id, actor=..., origin=..., text="insurer answered")      # history only
    m.link(id, "email", "<message-id>", actor=..., origin=..., label="subject")
    m.list("personal:owner"), m.get(id), m.events(id), m.links(id), m.find_by_link(...)
    m.undo(change_id, actor=...)                                          # [Undo]
    m.job_status(job_id, "paused", ...), m.job_reschedule(job_id, "every 2h", ...)

Rules enforced here, whoever calls:
- States: open -> waiting_on_owner | waiting_on_other | scheduled -> done | dropped. Every state
  except done/dropped has a next action date (also a CHECK in migration 0018).
- Every change that the owner could regret returns a `Change` whose id is the [Undo] handle. Undo
  restores the old values only if nobody changed the same fields since (else it says so).
- Deleting a matter purges its history; it is the only operation that cannot be undone, so the
  Telegram side asks once before calling `delete`.
- caller / scope / owner are resolved by the coordinator, never taken from model text (PA 2.7).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from agent_harbor.db.repository import Database, iso, parse_iso
from agent_harbor.engine import jobs as J

STATES = ("open", "waiting_on_owner", "waiting_on_other", "scheduled", "done", "dropped")
ACTIVE = ("open", "waiting_on_owner", "waiting_on_other", "scheduled")
CLOSED = ("done", "dropped")
PRIORITIES = ("low", "normal", "high", "urgent")
LINK_KINDS = ("email", "thread", "file", "event", "reminder", "url", "job", "task", "note")
FIELDS = ("title", "kind", "state", "next_action", "next_action_at", "due_at", "priority", "summary")
_DATE_FIELDS = ("next_action_at", "due_at")
UNDO_WINDOW_S = 7 * 86400  # [Undo] offered for a week; older changes are history only
DEFAULT_HOUR = 9  # "tomorrow", "monday", "2026-11-03": 09:00 local
QUIET_START, QUIET_END = 22, 7  # decision 7: 22:00-07:00 only urgent things
log = logging.getLogger("agent_harbor.engine.matters")
# task 0054 (W20): extra digest sections, registered by later packages at import time.
# fn(db, scope, now, tz, since) -> [(title, lines, counts)]
DIGEST_EXTRAS: list[Callable] = []
# review round 1 (finding 6): sections only the today summary (awareness/summaries.py) adds, same
# signature; the old digest gets them by its own path (the harbor-files part: gateway/matters_topic)
SUMMARY_EXTRAS: list[Callable] = []
STATE_LABEL = {
    "open": "Shelly is on it",
    "waiting_on_owner": "waiting on you",
    "waiting_on_other": "waiting on others",
    "scheduled": "scheduled",
    "done": "done",
    "dropped": "dropped",
}


@dataclass(frozen=True)
class Who:
    """Whose matter: the bot instance, the data scope and the person (PA 2.7)."""

    caller: str
    scope: str
    owner: str


PERSONAL = Who("shelly", "personal:owner", "owner")


@dataclass(frozen=True)
class Change:
    """One undoable change. `change_id` is the [Undo] handle; `text` the one-line confirmation."""

    change_id: int
    entity: str  # matter:<id> | job:<id> | link:<id>
    op: str
    text: str
    matter_id: int | None = None
    job_id: int | None = None


class NotFound(LookupError):
    pass


def cancel_followups(c: sqlite3.Connection, db: Database, matter_id: int, actor: str, reason: str) -> dict:
    """Task 0132 (WP3 3.6): the one cancel helper of done, drop and delete, inside the caller's
    transaction. Pending `reminder` rows -> cancelled, the matter's wake jobs -> cancelled; one audit
    row each. Reopening does not bring them back (the reopen card asks). Returns the ids."""
    rids = [
        int(r[0])
        for r in c.execute(
            "SELECT reminder_id FROM reminder WHERE matter_id=? AND state='pending'", (int(matter_id),)
        )
    ]
    jids = [
        int(r[0])
        for r in c.execute(
            "SELECT job_id FROM job WHERE matter_id=? AND kind='wake'"
            " AND status IN ('active','paused','failing')",
            (int(matter_id),),
        )
    ]
    if rids:
        c.execute(
            f"UPDATE reminder SET state='cancelled' WHERE reminder_id IN ({','.join('?' * len(rids))})", rids
        )
    if jids:
        c.execute(
            f"UPDATE job SET status='cancelled', updated_at=? WHERE job_id IN ({','.join('?' * len(jids))})",
            (db.now(), *jids),
        )
    for rid in rids:
        db.audit(
            actor,
            "reminder.cancel",
            "ok",
            entity=f"reminder:{rid}",
            metadata={"reason": reason, "matter_id": matter_id},
        )
    for jid in jids:
        db.audit(
            actor,
            "job.cancel",
            "ok",
            entity=f"job:{jid}",
            metadata={"reason": reason, "matter_id": matter_id},
        )
    return {"reminders": rids, "jobs": jids}


# ---- time helpers (pure) ------------------------------------------------------------------------


def _aware(dt: datetime | None, name: str) -> datetime | None:
    if dt is None:
        return None
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        raise ValueError(f"{name} must be an aware datetime")
    return dt.astimezone(UTC)


def local(ts: str | datetime | None, tz: str) -> datetime | None:
    if ts is None:
        return None
    dt = parse_iso(ts) if isinstance(ts, str) else ts
    return dt.astimezone(ZoneInfo(tz))


def fmt_when(ts: str | datetime | None, tz: str, with_time: bool = True) -> str:
    """'Fri Nov 7 09:00' in the local zone ('' for None)."""
    d = local(ts, tz)
    if d is None:
        return ""
    s = f"{d:%a %b} {d.day}"
    return f"{s} {d:%H:%M}" if with_time else s


def quiet_hours(now: datetime, tz: str, who: Who | None = None) -> bool:
    """Decision 7, now the `quiet_hours` setting (task 0081; default 22:00-07:00 = QUIET_START /
    QUIET_END) of the scope's person, read from the coordinator's settings cache (a change is
    live the same minute); the `timezone` setting, when set, wins over `tz`."""
    from agent_harbor.awareness import settings as S

    w = who or PERSONAL
    return S.in_quiet_hours(None, w.owner, w.scope, now, tz)


_WEEKDAYS = {
    **{d: i for i, d in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))},
    **{
        d: i
        for i, d in enumerate(("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))
    },
    # Spanish (the owner writes both)
    **{
        d: i for i, d in enumerate(("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"))
    },
    "miércoles": 2,
    "sábado": 5,
    "lun": 0,
    "mar": 1,
    "mie": 2,
    "jue": 3,
    "vie": 4,
    "sab": 5,
    "dom": 6,
}
_REL_RE = re.compile(r"(\d{1,3})\s*(h|d|w)")
_HHMM_RE = re.compile(r"(?:at\s+|a las\s+)?(\d{1,2})(?::(\d{2}))?")
_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _clock(text: str) -> time | None:
    m = _HHMM_RE.fullmatch(text.strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if h > 23 or mi > 59:
        return None
    return time(h, mi)


def parse_when(text: str, now: datetime, tz: str) -> datetime:
    """A snooze target from a short phrase, as an aware UTC datetime in the future.

    Accepts: '3h', '2d', '1w'; 'tomorrow' / 'mañana' [HH:MM]; a weekday (en/es, the next one,
    never today) [HH:MM]; 'YYYY-MM-DD' [HH:MM]. Dates without a time mean 09:00 local.
    Raises ValueError with a short usage hint."""
    z = ZoneInfo(tz)
    s = " ".join((text or "").strip().lower().split())
    if not s:
        raise ValueError("say when: 3h, 2d, 1w, tomorrow, monday or 2026-11-03 [09:00]")
    m = _REL_RE.fullmatch(s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if n < 1:
            raise ValueError("the time must be in the future")
        delta = {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit]
        return (now + delta).astimezone(UTC)
    word, _, rest = s.partition(" ")
    at = _clock(rest) if rest else time(DEFAULT_HOUR)
    if at is None:
        raise ValueError(f"cannot read the time {rest!r}; use HH:MM")
    today = now.astimezone(z).date()
    day: date | None = None
    if word in ("tomorrow", "mañana", "manana"):
        day = today + timedelta(days=1)
    elif word in ("today", "hoy"):
        day = today
    elif word in _WEEKDAYS:
        ahead = (_WEEKDAYS[word] - today.weekday()) % 7 or 7
        day = today + timedelta(days=ahead)
    else:
        dm = _DATE_RE.fullmatch(word)
        if dm:
            try:
                day = date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
            except ValueError as e:
                raise ValueError(f"bad date {word!r}") from e
    if day is None:
        raise ValueError("say when: 3h, 2d, 1w, tomorrow, monday or 2026-11-03 [09:00]")
    out = datetime.combine(day, at).replace(tzinfo=z).astimezone(UTC)
    if out <= now:
        raise ValueError("that time is already past")
    return out


_EVERY_WORD = re.compile(r"(\d{1,7})\s*(s|m|min|h|d)")


def schedule_from_words(text: str) -> str:
    """'/job <n> every <when>' -> a schedule string for jobs.parse_schedule.

    '30m', '6h', '1d' -> 'every ..'; 'day 08:00' / 'daily at 8' -> cron daily; 'fri 08:00' /
    'friday at 8' -> cron weekly; 'cron <5 fields>' and 'at <time>' pass through."""
    s = " ".join((text or "").strip().lower().split())
    if s.startswith("cron ") or s.startswith("at "):
        return s
    s = s.removeprefix("every ").strip()
    m = _EVERY_WORD.fullmatch(s)
    if m:
        unit = {"min": "m"}.get(m.group(2), m.group(2))
        return f"every {m.group(1)}{unit}"
    word, _, rest = s.partition(" ")
    at = _clock(rest) if rest else time(DEFAULT_HOUR)
    if at is None:
        raise J.ScheduleError(f"cannot read the time {rest!r}; use HH:MM")
    if word in ("day", "daily", "dia", "día", "diario"):
        return f"cron {at.minute} {at.hour} * * *"
    if word in _WEEKDAYS:
        dow = (_WEEKDAYS[word] + 1) % 7  # cron: 0 = Sunday
        return f"cron {at.minute} {at.hour} * * {dow}"
    raise J.ScheduleError("use: every 6h, every day 08:00, every friday 08:00, or cron <5 fields>")


# ---- the store ----------------------------------------------------------------------------------


def _clean_text(value, name: str, limit: int, required: bool = False) -> str:
    s = "" if value is None else str(value).strip()
    if required and not s:
        raise ValueError(f"{name} must not be empty")
    if len(s) > limit:
        raise ValueError(f"{name} longer than {limit} characters")
    return s


class Matters:
    def __init__(self, db: Database):
        self.db = db

    # ---- reading --------------------------------------------------------------------------------

    def get(self, matter_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM matter WHERE matter_id=?", (int(matter_id),))

    def _must(self, c: sqlite3.Connection, matter_id: int) -> sqlite3.Row:
        row = c.execute("SELECT * FROM matter WHERE matter_id=?", (int(matter_id),)).fetchone()
        if row is None:
            raise NotFound(f"no matter {matter_id}")
        return row

    def list(self, scope: str, states: tuple[str, ...] = ACTIVE, limit: int = 50) -> list[sqlite3.Row]:
        """Matters of a scope in these states, next action first (no date last)."""
        states = tuple(s for s in states if s in STATES) or ("",)
        return self.db.query(
            f"SELECT * FROM matter WHERE scope=? AND state IN ({','.join('?' * len(states))})"
            " ORDER BY next_action_at IS NULL, next_action_at, matter_id LIMIT ?",
            (scope, *states, int(limit)),
        )

    def events(self, matter_id: int, limit: int = 200) -> list[sqlite3.Row]:
        return self.db.query(
            "SELECT * FROM matter_event WHERE matter_id=? ORDER BY event_id DESC LIMIT ?",
            (int(matter_id), int(limit)),
        )[::-1]

    def links(self, matter_id: int) -> list[sqlite3.Row]:
        return self.db.query(
            "SELECT * FROM matter_link WHERE matter_id=? ORDER BY link_id", (int(matter_id),)
        )

    def find_by_link(self, scope: str, kind: str, ref: str) -> list[sqlite3.Row]:
        """Matters of a scope linked to this ref (e.g. W15: the reply to a known email thread)."""
        return self.db.query(
            "SELECT m.* FROM matter m JOIN matter_link l ON l.matter_id=m.matter_id"
            " WHERE m.scope=? AND l.kind=? AND l.ref=? ORDER BY m.matter_id",
            (scope, kind, ref),
        )

    def change(self, change_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM engine_change WHERE change_id=?", (int(change_id),))

    def last_undoable(self, entity: str) -> sqlite3.Row | None:
        """The newest change of an entity that [Undo] can still revert (not undone, under a week)."""
        since = iso(self.db.clock() - timedelta(seconds=UNDO_WINDOW_S))
        return self.db.one(
            "SELECT * FROM engine_change WHERE entity=? AND undone_at IS NULL AND op != 'undo'"
            " AND at >= ? ORDER BY change_id DESC LIMIT 1",
            (entity, since),
        )

    # ---- writing: internals ---------------------------------------------------------------------

    def _validate(self, fields: dict, current: dict | None) -> dict:
        """Normalise the given fields; check them against the row they will produce."""
        out: dict = {}
        for k, v in fields.items():
            if k not in FIELDS:
                raise ValueError(f"unknown matter field {k!r}")
            if k == "title":
                out[k] = _clean_text(v, "title", 200, required=True)
            elif k in ("kind",):
                out[k] = _clean_text(v, k, 40).lower()
            elif k == "next_action":
                out[k] = _clean_text(v, k, 500)
            elif k == "summary":
                out[k] = _clean_text(v, k, 2000)
            elif k == "state":
                if v not in STATES:
                    raise ValueError(f"state must be one of {', '.join(STATES)}")
                out[k] = v
            elif k == "priority":
                if v not in PRIORITIES:
                    raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
                out[k] = v
            elif k in _DATE_FIELDS:
                if isinstance(v, str):
                    out[k] = iso(parse_iso(v))
                else:
                    d = _aware(v, k)
                    out[k] = iso(d) if d is not None else None
        merged = {**(current or {}), **out}
        if merged.get("state") in ACTIVE and not merged.get("next_action_at"):
            raise ValueError(f"a matter in state {merged.get('state')!r} needs a next action date (PA 1.2)")
        return out

    @staticmethod
    def _loud(before: dict, after: dict) -> str | None:
        """A real change (PA 7.1: notifies) -> a short note; minor ones edit the card silently."""
        if "state" in after and after["state"] != before.get("state"):
            st = after["state"]
            if st == "waiting_on_owner":
                return "needs you"
            if st in CLOSED:
                return st
            if before.get("state") in CLOSED:
                return "reopened"
        if "due_at" in after and after["due_at"] != before.get("due_at") and after["due_at"]:
            return "new deadline"
        if after.get("priority") == "urgent" and before.get("priority") != "urgent":
            return "urgent now"
        return None

    def _record(
        self,
        c: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        actor: str,
        origin: str,
        entity: str,
        op: str,
        before: dict,
        after: dict,
    ) -> int:
        cur = c.execute(
            "INSERT INTO engine_change (caller, scope, owner, actor, origin, entity, op, before, after, at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                row["caller"],
                row["scope"],
                row["owner"],
                actor,
                origin,
                entity,
                op,
                json.dumps(before, sort_keys=True),
                json.dumps(after, sort_keys=True),
                self.db.now(),
            ),
        )
        return int(cur.lastrowid)

    def _event(
        self,
        c: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        actor: str,
        origin: str,
        type_: str,
        text: str = "",
        data: dict | None = None,
        change_id: int | None = None,
    ) -> int:
        cur = c.execute(
            "INSERT INTO matter_event (matter_id, caller, scope, owner, actor, origin, type, text, data,"
            " change_id, at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["matter_id"],
                row["caller"],
                row["scope"],
                row["owner"],
                actor,
                origin,
                type_,
                text[:2000],
                json.dumps(data, sort_keys=True) if data else None,
                change_id,
                self.db.now(),
            ),
        )
        return int(cur.lastrowid)

    def _touch_card(
        self, c: sqlite3.Connection, matter_id: int, note: str | None, notify: bool | None
    ) -> None:
        """Flag the Telegram card for an edit (or a post if it was never sent). `note` + loud: the
        gateway also posts one line, so a real change notifies (PA 7.1)."""
        loud = bool(note) if notify is None else bool(notify)
        c.execute(
            "UPDATE matter SET card_state=CASE WHEN card_outbound_id IS NULL THEN 'post' ELSE 'edit' END,"
            " card_loud=CASE WHEN ? THEN 1 ELSE card_loud END,"
            " card_note=CASE WHEN ? THEN ? ELSE card_note END WHERE matter_id=?",
            (int(loud), int(loud and bool(note)), note, matter_id),
        )

    def _apply(
        self,
        c: sqlite3.Connection,
        row: sqlite3.Row,
        values: dict,
        *,
        actor: str,
        origin: str,
        op: str,
        note: str = "",
        notify: bool | None = None,
        record: bool = True,
    ) -> tuple[int | None, dict, dict]:
        """Write changed fields (+ closed_at bookkeeping), history and the change row."""
        current = dict(row)
        changed = {k: v for k, v in values.items() if current.get(k) != v}
        if not changed:
            return None, {}, {}
        if "state" in changed:
            if changed["state"] in CLOSED and current["state"] not in CLOSED:
                changed["closed_at"] = self.db.now()
            elif changed["state"] in ACTIVE and current["state"] in CLOSED:
                changed["closed_at"] = None
        if "next_action_at" in changed:
            changed["woke_at"] = None  # a new date wakes again
        closing = changed.get("state") in CLOSED and current["state"] not in CLOSED
        before = {k: current.get(k) for k in changed}
        sets = ", ".join(f"{k}=?" for k in changed)
        c.execute(
            f"UPDATE matter SET {sets}, updated_at=? WHERE matter_id=?",
            (*changed.values(), self.db.now(), row["matter_id"]),
        )
        entity = f"matter:{row['matter_id']}"
        if closing:  # task 0132 (WP3 3.6): done/drop cancels the matter's reminders and wake jobs
            cancel_followups(c, self.db, int(row["matter_id"]), actor, "matter closed")
        change_id = (
            self._record(
                c, row, actor=actor, origin=origin, entity=entity, op=op, before=before, after=changed
            )
            if record
            else None
        )
        shown = {k: v for k, v in changed.items() if k in FIELDS}
        self._event(
            c,
            row,
            actor=actor,
            origin=origin,
            type_=op,
            text=note or describe(shown),
            data={"before": {k: before[k] for k in shown}, "after": shown},
            change_id=change_id,
        )
        if notify is None and actor.startswith("telegram:"):
            notify = False  # the owner's own change: he already got the confirmation with [Undo]
        loud_note = self._loud(before, changed)
        if notify and not loud_note:
            loud_note = describe(shown)  # forced notify: say what changed
        self._touch_card(c, row["matter_id"], loud_note, notify)
        self.db.audit(
            actor, f"matter.{op}", "ok", entity=entity, metadata={"origin": origin, "fields": sorted(shown)}
        )
        return change_id, before, changed

    # ---- writing: the API -----------------------------------------------------------------------

    def open(
        self,
        who: Who,
        *,
        title: str,
        next_action_at: datetime,
        actor: str,
        origin: str,
        next_action: str = "",
        state: str = "open",
        kind: str = "",
        due_at: datetime | None = None,
        priority: str = "normal",
        summary: str = "",
        creator: str | None = None,
    ) -> Change:
        """Open a matter. A new card is posted in the Matters topic (it notifies). [Undo] drops it."""
        J.check_ident("caller", who.caller)
        J.check_scope(who.scope)
        J.check_ident("owner", who.owner)
        creator = creator or (who.owner if actor.startswith("telegram:") else who.caller)
        J.check_ident("creator", creator)
        _clean_text(origin, "origin", 120, required=True)
        if state not in ACTIVE:
            raise ValueError("a new matter must be in an active state")
        vals = self._validate(
            {
                "title": title,
                "kind": kind,
                "state": state,
                "next_action": next_action,
                "next_action_at": next_action_at,
                "due_at": due_at,
                "priority": priority,
                "summary": summary,
            },
            None,
        )
        now = self.db.now()
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO matter (caller, scope, owner, creator, origin, title, kind, state, next_action,"
                " next_action_at, due_at, priority, summary, card_state, card_loud, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'post',1,?,?)",
                (
                    who.caller,
                    who.scope,
                    who.owner,
                    creator,
                    origin,
                    vals["title"],
                    vals["kind"],
                    vals["state"],
                    vals["next_action"],
                    vals["next_action_at"],
                    vals["due_at"],
                    vals["priority"],
                    vals["summary"],
                    now,
                    now,
                ),
            )
            mid = int(cur.lastrowid)
            row = self._must(c, mid)
            entity = f"matter:{mid}"
            change_id = self._record(
                c,
                row,
                actor=actor,
                origin=origin,
                entity=entity,
                op="open",
                before={},
                after={"state": vals["state"]},
            )
            self._event(
                c, row, actor=actor, origin=origin, type_="opened", text=vals["title"], change_id=change_id
            )
            self.db.audit(
                actor, "matter.open", "ok", entity=entity, metadata={"origin": origin, "scope": who.scope}
            )
        return Change(change_id, entity, "open", f"Opened matter {mid}: {vals['title']}", matter_id=mid)

    def update(
        self, matter_id: int, *, actor: str, origin: str, note: str = "", notify: bool | None = None, **fields
    ) -> Change | None:
        """Change any of FIELDS. Returns None when nothing changed. `notify`: None = by the rules
        (state to waiting on you / done / dropped / reopened, a new deadline, urgent), else forced."""
        with self.db.tx() as c:
            row = self._must(c, matter_id)
            vals = self._validate(fields, dict(row))
            if vals.get("state") in ACTIVE and row["state"] in CLOSED and "next_action_at" not in vals:
                if row["next_action_at"] is None or parse_iso(row["next_action_at"]) <= self.db.clock():
                    raise ValueError("reopening needs a new next action date")
            change_id, _, changed = self._apply(
                c, row, vals, actor=actor, origin=origin, op="update", note=note, notify=notify
            )
        if change_id is None:
            return None
        return Change(
            change_id,
            f"matter:{matter_id}",
            "update",
            f"Matter {matter_id}: {describe(changed)}",
            matter_id=matter_id,
        )

    def done(self, matter_id: int, *, actor: str, origin: str, note: str = "") -> Change | None:
        return self.update(matter_id, actor=actor, origin=origin, note=note, state="done")

    def drop(self, matter_id: int, *, actor: str, origin: str, note: str = "") -> Change | None:
        """Dropping keeps the history (only `delete` purges it)."""
        return self.update(matter_id, actor=actor, origin=origin, note=note, state="dropped")

    def snooze(self, matter_id: int, until: datetime, *, actor: str, origin: str) -> Change | None:
        """Move the next action date. A closed matter is not snoozed (reopen it instead)."""
        row = self.get(matter_id)
        if row is None:
            raise NotFound(f"no matter {matter_id}")
        if row["state"] in CLOSED:
            raise ValueError(f"matter {matter_id} is {row['state']}; reopen it first")
        if _aware(until, "until") <= self.db.clock():
            raise ValueError("snooze to a time in the future")
        return self.update(matter_id, actor=actor, origin=origin, next_action_at=until)

    def reopen(
        self, matter_id: int, *, actor: str, origin: str, next_action_at: datetime | None = None
    ) -> Change | None:
        """Back to 'open'. Without a date: tomorrow 09:00 in the caller's eyes is the gateway's
        job; here the default is 24 h from now."""
        at = next_action_at or (self.db.clock() + timedelta(days=1))
        return self.update(matter_id, actor=actor, origin=origin, state="open", next_action_at=at)

    def add_event(
        self,
        matter_id: int,
        *,
        actor: str,
        origin: str,
        text: str,
        type_: str = "note",
        data: dict | None = None,
    ) -> int:
        """History only (not undoable): 'insurer answered', 'draft ready' ... Edits the card
        silently (its 'last change' line)."""
        text = _clean_text(text, "text", 2000, required=True)
        type_ = J.check_ident("type", type_)
        with self.db.tx() as c:
            row = self._must(c, matter_id)
            eid = self._event(c, row, actor=actor, origin=origin, type_=type_, text=text, data=data)
            c.execute("UPDATE matter SET updated_at=? WHERE matter_id=?", (self.db.now(), row["matter_id"]))
            self._touch_card(c, row["matter_id"], None, False)
        return eid

    def link(
        self, matter_id: int, kind: str, ref: str, *, actor: str, origin: str, label: str = ""
    ) -> Change | None:
        """Tie an email, thread, file, event, URL, job ... to a matter. None if already linked."""
        if kind not in LINK_KINDS:
            raise ValueError(f"link kind must be one of {', '.join(LINK_KINDS)}")
        ref = _clean_text(ref, "ref", 1000, required=True)
        label = _clean_text(label, "label", 200)
        with self.db.tx() as c:
            row = self._must(c, matter_id)
            cur = c.execute(
                "INSERT OR IGNORE INTO matter_link (matter_id, caller, scope, owner, kind, ref, label,"
                " created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    row["matter_id"],
                    row["caller"],
                    row["scope"],
                    row["owner"],
                    kind,
                    ref,
                    label,
                    self.db.now(),
                ),
            )
            if cur.rowcount != 1:
                return None
            lid = int(cur.lastrowid)
            entity = f"link:{lid}"
            change_id = self._record(
                c,
                row,
                actor=actor,
                origin=origin,
                entity=entity,
                op="link",
                before={},
                after={"matter_id": row["matter_id"], "kind": kind, "ref": ref},
            )
            self._event(
                c,
                row,
                actor=actor,
                origin=origin,
                type_="linked",
                text=f"{kind}: {label or ref}"[:300],
                change_id=change_id,
            )
            self._touch_card(c, row["matter_id"], None, False)
            self.db.audit(
                actor, "matter.link", "ok", entity=f"matter:{row['matter_id']}", metadata={"kind": kind}
            )
        return Change(
            change_id, entity, "link", f"Linked {kind} to matter {matter_id}", matter_id=int(matter_id)
        )

    def unlink(self, link_id: int, *, actor: str, origin: str) -> bool:
        with self.db.tx() as c:
            lk = c.execute("SELECT * FROM matter_link WHERE link_id=?", (int(link_id),)).fetchone()
            if lk is None:
                return False
            row = self._must(c, lk["matter_id"])
            c.execute("DELETE FROM matter_link WHERE link_id=?", (lk["link_id"],))
            self._event(
                c,
                row,
                actor=actor,
                origin=origin,
                type_="unlinked",
                text=f"{lk['kind']}: {lk['label'] or lk['ref']}"[:300],
            )
            self._touch_card(c, row["matter_id"], None, False)
        return True

    def delete(self, matter_id: int, *, actor: str) -> bool:
        """Purge a matter and its whole history (decision 16: the one thing that asks first).
        Its pending reminders are cancelled and its jobs lose the link. Returns False if gone."""
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM matter WHERE matter_id=?", (int(matter_id),)).fetchone()
            if row is None:
                return False
            mid = row["matter_id"]
            cancel_followups(c, self.db, mid, actor, "matter deleted")
            c.execute("UPDATE job SET matter_id=NULL WHERE matter_id=?", (mid,))
            c.execute("DELETE FROM matter_link WHERE matter_id=?", (mid,))
            c.execute("DELETE FROM matter_event WHERE matter_id=?", (mid,))
            c.execute("DELETE FROM engine_change WHERE entity=?", (f"matter:{mid}",))
            c.execute("DELETE FROM matter WHERE matter_id=?", (mid,))
            # the audit row keeps that it existed, not what it was about
            self.db.audit(actor, "matter.delete", "ok", entity=f"matter:{mid}")
        return True

    # ---- undo -----------------------------------------------------------------------------------

    def undo(self, change_id: int, *, actor: str) -> tuple[bool, str]:
        """Revert one change. Refused (False, reason) when it is already undone, too old, or the
        same fields changed again since (the newer change wins; undo that one first)."""
        with self.db.tx() as c:
            ch = c.execute("SELECT * FROM engine_change WHERE change_id=?", (int(change_id),)).fetchone()
            if ch is None:
                return False, "Nothing to undo."
            if ch["undone_at"] is not None:
                return False, "Already undone."
            if ch["op"] == "undo":
                return False, "That was an undo."
            if (self.db.clock() - parse_iso(ch["at"])).total_seconds() > UNDO_WINDOW_S:
                return False, "Too old to undo."
            before, after = json.loads(ch["before"]), json.loads(ch["after"])
            kind, _, num = ch["entity"].partition(":")
            ok, msg = getattr(self, f"_undo_{kind}")(c, int(num), ch, before, after, actor)
            if ok:
                c.execute(
                    "UPDATE engine_change SET undone_at=?, undone_by=? WHERE change_id=?",
                    (self.db.now(), actor, ch["change_id"]),
                )
                self.db.audit(
                    actor, "engine.undo", "ok", entity=ch["entity"], metadata={"change": ch["change_id"]}
                )
            return ok, msg

    def _undo_matter(self, c, mid, ch, before, after, actor) -> tuple[bool, str]:
        row = c.execute("SELECT * FROM matter WHERE matter_id=?", (mid,)).fetchone()
        if row is None:
            return False, "That matter is gone."
        if ch["op"] == "open":  # undoing the creation drops it (history kept)
            if row["state"] in CLOSED:
                return False, f"Matter {mid} is already {row['state']}."
            self._apply(
                c,
                row,
                {"state": "dropped"},
                actor=actor,
                origin="undo",
                op="undo",
                note="undo: dropped",
                notify=False,
                record=False,
            )
            return True, f"Undone: matter {mid} dropped."
        # only the user-visible fields count (woke_at / closed_at are bookkeeping)
        if any(row[k] != v for k, v in after.items() if k in FIELDS):
            return False, f"Matter {mid} changed again since; not undone."
        restore = {k: v for k, v in before.items() if k in FIELDS}
        merged = {**dict(row), **restore}
        if merged["state"] in ACTIVE and not merged["next_action_at"]:
            return False, "Cannot undo: it would leave the matter without a next action date."
        self._apply(
            c,
            row,
            restore,
            actor=actor,
            origin="undo",
            op="undo",
            note=f"undo: {describe(restore)}",
            notify=False,
            record=False,
        )
        if "closed_at" in before:  # restore the exact closing time, not 'now'
            c.execute("UPDATE matter SET closed_at=? WHERE matter_id=?", (before["closed_at"], mid))
        return True, f"Undone: matter {mid} {describe(restore)}."

    def _undo_link(self, c, lid, ch, before, after, actor) -> tuple[bool, str]:
        lk = c.execute("SELECT * FROM matter_link WHERE link_id=?", (lid,)).fetchone()
        if lk is None:
            return False, "That link is gone."
        row = self._must(c, lk["matter_id"])
        c.execute("DELETE FROM matter_link WHERE link_id=?", (lid,))
        self._event(
            c, row, actor=actor, origin="undo", type_="unlinked", text=f"undo: {lk['kind']} link removed"
        )
        self._touch_card(c, row["matter_id"], None, False)
        return True, f"Undone: {lk['kind']} unlinked from matter {row['matter_id']}."

    def _undo_job(self, c, jid, ch, before, after, actor) -> tuple[bool, str]:
        job = c.execute("SELECT * FROM job WHERE job_id=?", (jid,)).fetchone()
        if job is None:
            return False, "That job is gone."
        if any(job[k] != v for k, v in after.items() if k in job.keys()):
            return False, f"Job {jid} changed again since; not undone."
        if "schedule" in before:
            self._set_schedule(c, job, before["schedule"])
        if "status" in before:
            extra = ", consecutive_failures=0" if before["status"] == "active" else ""
            c.execute(
                f"UPDATE job SET status=?, updated_at=?{extra} WHERE job_id=?",
                (before["status"], self.db.now(), jid),
            )
        what = ", ".join(f"{k} {v}" for k, v in before.items())
        return True, f"Undone: job {jid} back to {what}."

    # ---- jobs (for /jobs, /job and the engine tool) ---------------------------------------------

    def job_status(self, job_id: int, status: str, *, actor: str, origin: str) -> Change | None:
        """Pause / resume / cancel a job with [Undo]. Resuming clears the failure count."""
        if status not in ("active", "paused", "cancelled"):
            raise ValueError("status must be active, paused or cancelled")
        with self.db.tx() as c:
            job = c.execute("SELECT * FROM job WHERE job_id=?", (int(job_id),)).fetchone()
            if job is None:
                raise NotFound(f"no job {job_id}")
            if job["status"] == status:
                return None
            if job["status"] == "done":
                raise ValueError(f"job {job_id} already ran (one-time); nothing to change")
            extra = ", consecutive_failures=0" if status == "active" else ""
            c.execute(
                f"UPDATE job SET status=?, updated_at=?{extra} WHERE job_id=?",
                (status, self.db.now(), job["job_id"]),
            )
            change_id = self._record(
                c,
                job,
                actor=actor,
                origin=origin,
                entity=f"job:{job['job_id']}",
                op="job_status",
                before={"status": job["status"]},
                after={"status": status},
            )
            self.db.audit(
                actor,
                "engine.job_status",
                "ok",
                entity=f"job:{job['job_id']}",
                metadata={"status": status, "origin": origin},
            )
        verb = {"active": "Resumed", "paused": "Paused", "cancelled": "Removed"}[status]
        return Change(change_id, f"job:{job_id}", "job_status", f"{verb} job {job_id}.", job_id=int(job_id))

    def _set_schedule(self, c, job, text: str) -> J.Schedule:
        now = self.db.clock()
        sched = J.parse_schedule(text, job["tz"], anchor=now)
        first = sched.next_after(now)
        if first is None:
            raise J.ScheduleError("that time is already past")
        offset = J.pick_offset_s(job["kind"], sched)
        c.execute(
            "UPDATE job SET schedule=?, anchor_at=?, offset_s=?, next_slot=?, next_run_at=?, updated_at=?"
            " WHERE job_id=?",
            (
                sched.text,
                iso(now),
                offset,
                iso(first),
                iso(first + timedelta(seconds=offset)),
                iso(now),
                job["job_id"],
            ),
        )
        return sched

    def job_reschedule(
        self, job_id: int, schedule: str, *, actor: str, origin: str, creator: str = J.OWNER_CREATOR
    ) -> Change:
        """New schedule for a job (jobs.parse_schedule syntax; see schedule_from_words). `creator`
        decides the limits: the owner only the absolute floor, an agent decision 10's limits."""
        with self.db.tx() as c:
            job = c.execute("SELECT * FROM job WHERE job_id=?", (int(job_id),)).fetchone()
            if job is None:
                raise NotFound(f"no job {job_id}")
            if job["status"] in ("cancelled", "done"):
                raise ValueError(f"job {job_id} is {job['status']}")
            sched = J.parse_schedule(schedule, job["tz"], anchor=self.db.clock())
            active = c.execute(
                "SELECT COUNT(*) FROM job WHERE scope=? AND status='active' AND job_id != ?",
                (job["scope"], job["job_id"]),
            ).fetchone()[0]
            reasons = J.limit_violations(
                creator=creator,
                kind=job["kind"],
                sched=sched,
                config=json.loads(job["config"] or "{}"),
                active_in_scope=active,
            )
            if reasons:
                raise J.JobLimitExceeded(reasons)
            old = job["schedule"]
            sched = self._set_schedule(c, job, schedule)
            change_id = self._record(
                c,
                job,
                actor=actor,
                origin=origin,
                entity=f"job:{job['job_id']}",
                op="job_schedule",
                before={"schedule": old},
                after={"schedule": sched.text},
            )
            self.db.audit(
                actor,
                "engine.job_schedule",
                "ok",
                entity=f"job:{job['job_id']}",
                metadata={"schedule": sched.text, "origin": origin},
            )
        return Change(
            change_id, f"job:{job_id}", "job_schedule", f"Job {job_id} now {sched.text}.", job_id=int(job_id)
        )

    # ---- wakes (PA 1.2: a matter never sits silent) ----------------------------------------------

    def due_wakes(self, now: datetime, limit: int = 20) -> list[sqlite3.Row]:
        """Active matters whose next action date has come and that were not announced for it."""
        return self.db.query(
            f"SELECT * FROM matter WHERE state IN ({','.join('?' * len(ACTIVE))}) AND next_action_at <= ?"
            " AND (woke_at IS NULL OR woke_at != next_action_at) ORDER BY next_action_at LIMIT ?",
            (*ACTIVE, iso(now), int(limit)),
        )

    def mark_woke(self, matter_id: int, next_action_at: str) -> bool:
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE matter SET woke_at=? WHERE matter_id=? AND next_action_at=?",
                (next_action_at, int(matter_id), next_action_at),
            )
            return cur.rowcount == 1

    # ---- the daily digest (PA 1.4: built by code, never by a model) ------------------------------

    def digest_due(self, scope: str, now: datetime, tz: str, at: time, late_s: int = 12 * 3600) -> str | None:
        """The local day whose digest should go out now, or None. It goes once per day, at or
        after `at` and at most `late_s` after it (a coordinator down at 07:30 sends it when back,
        not in the evening)."""
        loc = now.astimezone(ZoneInfo(tz))
        target = datetime.combine(loc.date(), at).replace(tzinfo=ZoneInfo(tz))
        if not (target <= loc <= target + timedelta(seconds=late_s)):
            return None
        day = loc.date().isoformat()
        if self.db.one("SELECT 1 FROM matter_digest WHERE scope=? AND day=?", (scope, day)):
            return None
        return day

    def last_digest_at(self, scope: str) -> datetime | None:
        """When the digest was last considered (sent or empty): 'done since the last digest'
        counts from there, so nothing done after an empty day is lost or shown twice."""
        r = self.db.one(
            "SELECT sent_at FROM matter_digest WHERE scope=? ORDER BY sent_at DESC LIMIT 1",
            (scope,),
        )
        return parse_iso(r["sent_at"]) if r else None

    def record_digest(self, who: Who, day: str, items: int) -> bool:
        """Mark the day handled (sent or empty). False if another round already did."""
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO matter_digest (caller, scope, owner, day, items, sent_at)"
                " VALUES (?,?,?,?,?,?)",
                (who.caller, who.scope, who.owner, day, int(items), self.db.now()),
            )
            return cur.rowcount == 1

    def build_digest(
        self,
        scope: str,
        now: datetime,
        tz: str,
        since: datetime | None = None,
        extra: list[tuple[str, list[str]]] | None = None,
    ) -> tuple[str, int]:
        """(text, number of items). 0 items = nothing to say: no message (decision 6).

        Sections: due today, due this week, waiting on you, done since the last digest, reminders
        that were too late to send (folded), new jobs, failing jobs. `extra`: more sections built
        by code elsewhere, appended at the end (W18: the file pipeline's daily filing digest, FP
        decision 8, folded in here so there is one digest message a day)."""
        since = since or (now - timedelta(days=1))
        z = ZoneInfo(tz)
        loc = now.astimezone(z)
        end_today = (
            datetime.combine(loc.date() + timedelta(days=1), time(0)).replace(tzinfo=z).astimezone(UTC)
        )
        end_week = end_today + timedelta(days=6)
        active = self.list(scope, ACTIVE, 200)

        def when(m) -> datetime:
            return parse_iso(m["due_at"] or m["next_action_at"])

        def line(m) -> str:
            nxt = f": {m['next_action']}" if m["next_action"] else ""
            due = f" (due {fmt_when(m['due_at'], tz, False)})" if m["due_at"] else ""
            return f"- {m['matter_id']} {m['title']}{nxt}{due}"

        waiting = [m for m in active if m["state"] == "waiting_on_owner"]
        rest = [m for m in active if m["state"] != "waiting_on_owner"]
        today = [m for m in rest if when(m) < end_today]
        week = [m for m in rest if end_today <= when(m) < end_week and m["due_at"]]
        closed = self.db.query(
            "SELECT * FROM matter WHERE scope=? AND state IN ('done','dropped') AND closed_at > ?"
            " ORDER BY closed_at",
            (scope, iso(since)),
        )
        folded = self.db.query(
            "SELECT * FROM reminder WHERE scope=? AND state='folded' AND delivered_at > ? ORDER BY due_at",
            (scope, iso(since)),
        )
        new_jobs = self.db.query(
            "SELECT * FROM job WHERE scope=? AND created_at > ? AND status != 'cancelled' ORDER BY job_id",
            (scope, iso(since)),
        )
        failing = self.db.query(
            "SELECT * FROM job WHERE scope=? AND status='failing' ORDER BY job_id", (scope,)
        )
        sections = [
            ("Due today", [line(m) for m in today]),
            ("Waiting on you", [line(m) for m in waiting]),
            ("Due this week", [line(m) for m in week]),
            (
                "Done since the last digest",
                [f"- {m['matter_id']} {m['title']} ({m['state']})" for m in closed],
            ),
            (
                "Reminders I could not send in time",
                [f"- {fmt_when(r['due_at'], tz)}: {r['text']}" for r in folded],
            ),
            (
                "New jobs",
                [f"- job {j['job_id']} {j['title']} ({j['schedule']}, by {j['creator']})" for j in new_jobs],
            ),
            (
                "Failing jobs (paused until you resume them)",
                [f"- job {j['job_id']} {j['title']}" for j in failing],
            ),
            *(extra or []),
        ]
        n = sum(len(items) for _, items in sections)
        # task 0054 (W20): sections from later packages (web checks, engine budget). Each returns
        # (title, lines, counts); lines that do not count never make a digest worth sending alone.
        for add in DIGEST_EXTRAS:  # (integration: not `extra`, which is W18's parameter above)
            try:
                for title, items, counts in add(self.db, scope, now, tz, since):
                    sections.append((title, items))
                    n += len(items) if counts else 0
            except Exception:  # noqa: BLE001 - an extra section must never cost the digest
                log.exception("digest section %s failed", getattr(add, "__name__", add))
        if not n:
            return "", 0
        out = [f"Digest, {loc:%a %b} {loc.day}"]
        for title, items in sections:
            if items:
                out.append(f"\n{title}:")
                out.extend(i[:300] for i in items[:20])
                if len(items) > 20:
                    out.append(f"- and {len(items) - 20} more")
        return "\n".join(out), n


def describe(fields: dict, tz: str | None = None) -> str:
    """'done', 'next action Fri Nov 7 09:00', 'due Sat Nov 15' ... for confirmations and history."""
    tz = tz or J.local_tz_name()
    parts = []
    for k, v in fields.items():
        if k not in FIELDS:
            continue
        if k == "state":
            parts.append(STATE_LABEL.get(v, v))
        elif k in _DATE_FIELDS:
            label = "next action" if k == "next_action_at" else "due"
            parts.append(f"{label} {fmt_when(v, tz) if v else 'none'}")
        elif k == "next_action":
            parts.append(f"next: {v}" if v else "no next action")
        else:
            parts.append(f"{k} {v}" if len(str(v)) < 60 else f"{k} changed")
    return ", ".join(parts) or "no change"
