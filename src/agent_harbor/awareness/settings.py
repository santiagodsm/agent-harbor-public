"""Settings (the design notes-7.3; read side task 0077 P1, write side task 0081 A4a).

Read side (P1 contract, unchanged):
    effective(c, person, scope, key) -> value     the row's value if one exists, else the registry
                                                  default (None = "the existing source decides")
    explicit(c, person, scope, key) -> value|None only an existing row (model_for needs to know
                                                  whether he set it)

Write side (A4a, design 7.2). Every change needs his tap, cosmetic or not:
    propose(c, person, scope, key, value, *, requested_by, origin) -> row   a pending setting_change
    decide(db, change_id, approve, user_id, chat_id, chat_type, hprefix) -> Decision   the tap
    undo(db, change_id, user_id, chat_id, chat_type, hprefix) -> Decision   back, no second tap
    expire(c, now=None) -> int                      pending changes older than 24 h -> expired
    history(c, person, scope, limit) / show_lines(c, person, scope)
A tap is accepted only from an approver of the row's person (today: that person's own Telegram
user, from profile_person, in his private chat; `approvers` is where a second one is added), with
the button's hash prefix matching the stored change, once. Only his own messages propose: an engine
session may propose only from his words or his chat (origin words/chat), never from a job or a
handoff (T3 text never becomes a setting, design 1.3).

Effective readers other packages call (person and scope explicit):
    quiet_window(c, person, scope) -> (start "HH:MM", end "HH:MM")
    in_quiet_hours(c, person, scope, now, tz=None) -> bool          (A7's attention policy)
    timezone(c, person, scope, fallback) -> str
    morning_brief(c, person, scope) -> (time "HH:MM", mode)         (A7's today summary)
    week_brief_time(c, person, scope) / weekly_review_time(...) -> (weekday 0-6, time)

The coordinator cache (design 7.3): `bind(db, person, scope)` at coordinator start installs the
agents.py override source (names, emojis, roles; every earlier name stays an alias) and serves
`cached(...)` reads (engine/matters.quiet_hours). Every write here invalidates it, so a change is
live the same minute without a restart. A 60 s reload covers a write by another process.

`c` is a sqlite3 connection (inside a lease transaction) or the coordinator's Database. Lookup is
exact on (person, scope, key). An older schema without the table reads as "no row".
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time as _time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from agent_harbor.awareness import _db
from agent_harbor.awareness import settings_registry as REG

log = logging.getLogger("agent_harbor.awareness.settings")

# engine ops owned here (engine/ops.py DELEGATED)
AVAILABLE_OPS: frozenset[str] = frozenset({"setting_propose", "setting_show"})
PREVIEW_KINDS: frozenset[str] = frozenset()

PENDING_TTL_S = 24 * 3600  # design 7.2: a pending change expires after 24 h
CB_PREFIX = "st:"  # st:a|r:<change>:<hash12> Approve / No, st:u:<change>:<hash12> Undo
PROPOSE_ORIGINS = ("words", "chat", "command")  # his own messages; never job:<n> / handoff
CACHE_TTL_S = 60.0
_TS = "%Y-%m-%dT%H:%M:%S.%fZ"  # = db.repository.iso


# ---- read side (P1) ------------------------------------------------------------------------------


def _rows(c, sql: str, args: tuple) -> list:
    if isinstance(c, sqlite3.Connection):
        return c.execute(sql, args).fetchall()
    return c.query(sql, args)


def explicit(c, person: str, scope: str, key: str):
    """The value he set (JSON-decoded), or None when there is no row. Never raises."""
    if not person or not scope or not key:
        return None
    try:
        rows = _rows(
            c, "SELECT value FROM setting WHERE person=? AND scope=? AND key=?", (person, scope, key)
        )
    except sqlite3.Error:
        return None
    if not rows:
        return None
    try:
        return json.loads(rows[0][0])
    except (TypeError, ValueError):
        log.warning("setting %s for %s/%s is not JSON; ignored", key, person, scope)
        return None


def effective(c, person: str, scope: str, key: str):
    """The effective value: his row, else the registry default. KeyError for an unregistered key."""
    entry = REG.lookup(key)
    if entry is None:
        raise KeyError(key)
    v = explicit(c, person, scope, key)
    return entry.default if v is None else v


# ---- effective readers for the schedulers and the attention policy --------------------------------


def _hm(text: str) -> int:
    h, m = str(text).split(":")
    return int(h) * 60 + int(m)


def _valid_or_default(key: str, value):
    try:
        return REG.validate(key, value)
    except ValueError:
        log.warning("setting %s has a bad value %r; using the default", key, value)
        return REG.default(key)


def _value(c, person, scope, key):
    v = explicit(c, person, scope, key) if c is not None else cached(person, scope, key)
    return REG.default(key) if v is None else _valid_or_default(key, v)


def quiet_window(c, person: str, scope: str) -> tuple[str, str]:
    """('22:00', '07:00') by default: the start and end of his quiet hours."""
    start, end = str(_value(c, person, scope, "quiet_hours")).split("-")
    return start, end


def quiet_window_minutes(start: str, end: str, local: datetime) -> bool:
    m, s, e = local.hour * 60 + local.minute, _hm(start), _hm(end)
    if s == e:
        return False  # an empty window: never quiet
    return s <= m < e if s < e else (m >= s or m < e)


def timezone(c, person: str, scope: str, fallback: str) -> str:
    v = explicit(c, person, scope, "timezone") if c is not None else cached(person, scope, "timezone")
    if v is None:
        return fallback
    try:
        return REG.validate("timezone", v)
    except ValueError:
        return fallback


def in_quiet_hours(c, person: str, scope: str, now: datetime, tz: str | None = None) -> bool:
    """True inside his quiet hours (the attention policy, A7, calls this; `c` None = the
    coordinator cache). Reads the row each call: a change moves the window the same minute."""
    zone = timezone(c, person, scope, tz or "UTC")
    start, end = quiet_window(c, person, scope)
    return quiet_window_minutes(start, end, now.astimezone(ZoneInfo(zone)))


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _weekday_time(c, person, scope, key) -> tuple[int, str]:
    day, at = str(_value(c, person, scope, key)).split(" ")
    return _DAYS.index(day), at


def morning_brief(c, person: str, scope: str) -> tuple[str, str]:
    """(time 'HH:MM', mode 'model'|'code'|'off') of the today summary (A7)."""
    return str(_value(c, person, scope, "morning_brief.time")), str(
        _value(c, person, scope, "morning_brief.mode")
    )


def week_brief_time(c, person: str, scope: str) -> tuple[int, str]:
    """(weekday 0 = Monday, 'HH:MM') of the week summary (A7)."""
    return _weekday_time(c, person, scope, "week_brief.time")


def weekly_review_time(c, person: str, scope: str) -> tuple[int, str]:
    """(weekday 0 = Monday, 'HH:MM') of the Sunday review (engine/review.py)."""
    return _weekday_time(c, person, scope, "weekly_review.time")


def person_for(c, scope: str) -> str | None:
    """The person of a scope ('personal:owner' -> 'owner'), via profile.person_of_scope."""
    from agent_harbor.profile import person_of_scope

    conn = c if isinstance(c, sqlite3.Connection) else getattr(c, "conn", None)
    return person_of_scope(conn, scope) if conn is not None else None


# ---- the coordinator cache ------------------------------------------------------------------------


class _Cache:
    def __init__(self, db, person: str | None, scope: str | None, resolve=None):
        self.db, self.person, self.scope = db, person, scope
        self.resolve = resolve  # () -> person | None, tried while no person is known (first start)
        self.rows: dict[tuple[str, str], dict] = {}
        self.names: dict[str, list[str]] = {}
        self.loaded = 0.0
        self.dirty = True
        self.gen = 0

    def _load(self) -> None:
        gen = self.gen  # an invalidate() during this load keeps the cache dirty
        rows: dict[tuple[str, str], dict] = {}
        names: dict[str, list[str]] = {}
        if not self.person and self.resolve is not None:
            try:
                self.person = self.resolve() or None
            except Exception:  # noqa: BLE001 - no person yet: the defaults
                self.person = None
            if self.person:
                self.scope = f"personal:{self.person}"
        try:
            for p, s, k, v in _rows(self.db, "SELECT person, scope, key, value FROM setting", ()):
                try:
                    rows.setdefault((p, s), {})[k] = json.loads(v)
                except (TypeError, ValueError):
                    continue
            if self.person and self.scope:
                # every name an agent ever had stays an alias (design 7.3)
                for k, old, new in _rows(
                    self.db,
                    "SELECT key, old_value, new_value FROM setting_change WHERE person=? AND scope=?"
                    " AND key LIKE 'agent.%.name' AND status IN ('applied','undone') ORDER BY change_id",
                    (self.person, self.scope),
                ):
                    aid = k[len("agent.") : -len(".name")]
                    for raw in (old, new):
                        try:
                            n = json.loads(raw) if raw else None
                        except (TypeError, ValueError):
                            n = None
                        if isinstance(n, str) and n:
                            names.setdefault(aid, []).append(n)
        except (sqlite3.Error, AttributeError) as e:  # a closed or older database: the defaults
            log.debug("settings cache not loaded: %s", e)
        self.rows, self.names = rows, names
        # no person yet (first start before the profile seed): try again on the next read
        self.loaded = _time.monotonic()
        self.dirty = self.gen != gen or (not self.person and self.resolve is not None)

    def get(self) -> tuple[dict, dict]:
        # no lock held while querying: a caller inside a db transaction on another thread must
        # never wait on this cache (two loads at once are harmless; the assignment is atomic)
        if self.dirty or _time.monotonic() - self.loaded > CACHE_TTL_S:
            self._load()
        return self.rows, self.names


_CACHE: _Cache | None = None


def bind(db, person: str | None, scope: str | None, resolve=None) -> None:
    """At coordinator start: serve cached reads from `db` and give agents.py its overrides.
    `resolve()` finds the person later when none is known yet (scope 'personal:<person>')."""
    global _CACHE
    _CACHE = _Cache(db, person, scope, resolve)
    from agent_harbor import agents

    agents.set_override_source(_agent_overrides)


def unbind() -> None:
    global _CACHE
    _CACHE = None
    from agent_harbor import agents

    agents.set_override_source(None)


def invalidate() -> None:
    if _CACHE is not None:
        _CACHE.gen += 1
        _CACHE.dirty = True


def bound() -> tuple[str | None, str | None]:
    return (_CACHE.person, _CACHE.scope) if _CACHE is not None else (None, None)


def cached(person: str | None, scope: str | None, key: str):
    """The explicit value from the coordinator cache, or None (no row, or no cache bound)."""
    if _CACHE is None or not person or not scope:
        return None
    rows, _ = _CACHE.get()
    return (rows.get((person, scope)) or {}).get(key)


def _agent_overrides() -> dict:
    if _CACHE is None:
        return {}
    rows, names = _CACHE.get()  # resolves the person first when none was known at start
    if not _CACHE.person:
        return {}
    mine = rows.get((_CACHE.person, _CACHE.scope)) or {}
    out: dict = {"agents": {}, "coordinator": {}}
    for k, v in mine.items():
        m = re.fullmatch(r"agent\.([a-z0-9][a-z0-9_:-]{0,63})\.(name|emoji|role)", k)
        if m and isinstance(v, str) and v:
            out["agents"].setdefault(m.group(1), {})[m.group(2)] = v
        elif k in ("coordinator.name", "coordinator.emoji") and isinstance(v, str) and v:
            out["coordinator"][k.split(".")[1]] = v
    for aid, ns in names.items():
        out["agents"].setdefault(aid, {})["names"] = ns
    return out


# ---- write side ---------------------------------------------------------------------------------


@dataclass
class Decision:
    text: str
    ok: bool
    change_id: int | None = None
    markup: dict | None = None


def _now(c) -> str:
    if hasattr(c, "now"):
        return c.now()
    return datetime.now(UTC).strftime(_TS)


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, _TS).replace(tzinfo=UTC)


def _dump(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def payload_hash(row) -> str:
    """The change a button is bound to: who, what, from, to, asked by whom, when."""
    body = _dump(
        {
            "person": row["person"],
            "scope": row["scope"],
            "key": row["key"],
            "old": row["old_value"],
            "new": row["new_value"],
            "by": row["requested_by"],
            "at": row["created_at"],
        }
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def coerce(key: str, value):
    """Light clean-up before validation: '4' -> 4 for numbers, 'on' -> True for booleans,
    'Opus' -> 'opus' for choices. The registry still decides."""
    k = REG.lookup(key)
    if k is None:
        return value
    if k.kind == "int" and isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,6}", value.strip()):
        return int(value)
    if k.kind == "bool" and isinstance(value, str):
        t = value.strip().lower()
        return {"true": True, "on": True, "yes": True, "false": False, "off": False, "no": False}.get(
            t, value
        )
    if k.kind == "enum" and isinstance(value, str):
        return value.strip().lower()
    return value


def check(key: str, value):
    """(cleaned value) or ValueError with the one-line reason he is shown."""
    reason = REG.writable(key)
    if reason:
        raise ValueError(reason)
    value = REG.validate(key, coerce(key, value))
    m = re.fullmatch(r"agent\.(.+)\.(name|emoji|role)", key)
    if m:
        from agent_harbor import agents

        if m.group(1) not in agents.AGENTS:
            raise ValueError(f"there is no agent {m.group(1)}")
        if m.group(2) == "name" and value.lower() in agents.taken_names(except_agent=m.group(1)):
            raise ValueError(f"{value} already names someone else")
    if key == "coordinator.name":
        from agent_harbor import agents

        others = agents.taken_names() - {agents.coordinator().name.lower(), agents.COORDINATOR.name.lower()}
        if value.lower() in others:
            raise ValueError(f"{value} already names an agent")
    return value


def current_display(c, person: str, scope: str, key: str):
    """What the key is now, for cards and /settings: the row, else the default, else the file."""
    v = explicit(c, person, scope, key)
    return v if v is not None else default_display(key)


def default_display(key: str):
    """The value without any row: the registry default, else agents.json / the machine's zone."""
    d = REG.default(key)
    if d is not None:
        return d
    from agent_harbor import agents

    m = re.fullmatch(r"agent\.(.+)\.(name|emoji|role)", key)
    if m and m.group(1) in agents.AGENTS:
        return getattr(agents.AGENTS[m.group(1)], m.group(2))
    if key in ("coordinator.name", "coordinator.emoji"):
        return getattr(agents.COORDINATOR, key.split(".")[1])
    if key == "timezone":
        from agent_harbor.engine import jobs as J

        return J.local_tz_name()
    return None


def propose(c, person: str, scope: str, key: str, value, *, requested_by: str, origin: str) -> dict:
    """Record a pending change (nothing takes effect until his tap). ValueError: the reason."""
    if not person or not scope:
        raise ValueError("no person for this chat")
    value = check(key, value)
    now = _now(c)

    def fn(conn: sqlite3.Connection) -> dict:
        cur = conn.execute(
            "SELECT value FROM setting WHERE person=? AND scope=? AND key=?", (person, scope, key)
        ).fetchone()
        old = cur[0] if cur else None
        shown = current_display(conn, person, scope, key)
        if _dump(value) == (old if old is not None else _dump(shown)):
            raise ValueError(f"{key} is already {value}")
        row = {
            "person": person,
            "scope": scope,
            "key": key,
            "old_value": old,
            "new_value": _dump(value),
            "requested_by": requested_by,
            "created_at": now,
        }
        h = payload_hash(row)
        cid = conn.execute(
            "INSERT INTO setting_change (person, scope, key, old_value, new_value, payload_sha256, status,"
            " requested_by, origin, created_at) VALUES (?,?,?,?,?,?, 'pending', ?,?,?)",
            (person, scope, key, old, row["new_value"], h, requested_by, origin[:40], now),
        ).lastrowid
        return dict(_change(conn, int(cid)))

    return _db.write(c, fn)


def _change(c, change_id: int):
    rows = _rows(c, "SELECT * FROM setting_change WHERE change_id=?", (int(change_id),))
    return rows[0] if rows else None


def change(c, change_id: int):
    return _change(c, change_id)


def approvers(c, person: str, scope: str) -> set[int]:
    """Telegram users who may decide a change of this person and scope: today the person's own
    (profile_person). A second approver (family scopes) is added here."""
    try:
        rows = _rows(c, "SELECT telegram_user_id FROM profile_person WHERE person=?", (person,))
    except sqlite3.Error:
        return set()
    return {int(r[0]) for r in rows if r[0] is not None}


def _allowed(c, row, user_id, chat_id, chat_type) -> bool:
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    return uid in approvers(c, row["person"], row["scope"]) and chat_type == "private" and chat_id == uid


def _label(key: str) -> str:
    m = re.fullmatch(r"agent\.(.+)\.(name|emoji|role)", key)
    if m:
        from agent_harbor import agents

        base = agents.AGENTS.get(m.group(1))
        who = agents.profile(m.group(1)).name if base else m.group(1)
        return f"{who}'s {m.group(2)}"
    return {
        "coordinator.name": "the coordinator's name",
        "coordinator.emoji": "the coordinator's emoji",
        "quiet_hours": "quiet hours",
        # task 0085 (A4b): "make work Drive read only" -> "Change work Drive access from full to read?"
        "access.drive.personal": "personal Drive access",
        "access.drive.work": "work Drive access",
        "access.calendar.write": "calendar writes",
        "access.reminders.write": "reminder writes",
        "access.contacts.write": "contact edits",
    }.get(key, key)


def _shown(raw) -> str:
    if raw is None:
        return "the default"
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return str(raw)
    if v is None:
        return "the default"
    if isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, list):
        return ", ".join(map(str, v)) or "(none)"
    return str(v)


def card_text(c, row) -> str:
    old = row["old_value"] if row["old_value"] is not None else _dump(default_display(row["key"]))
    return (
        f"Change {_label(row['key'])} from {_shown(old)} to {_shown(row['new_value'])}? "
        f"(setting {row['key']}, change #{row['change_id']}). Nothing changes unless you tap Approve; "
        "the request expires in 24 h."
    )


def callback(kind: str, change_id: int, h: str) -> str:
    return f"{CB_PREFIX}{kind}:{int(change_id)}:{h[:12]}"


_CB = re.compile(r"st:([aru]):([0-9]{1,9}):([0-9a-f]{12})")


def parse_callback(data: str | None) -> tuple[str, int, str] | None:
    m = _CB.fullmatch(data or "")
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def is_callback(data: str | None) -> bool:
    return bool(data) and str(data).startswith(CB_PREFIX)


def card_markup(row) -> dict:
    h = row["payload_sha256"]
    return {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": callback("a", row["change_id"], h)},
                {"text": "No", "callback_data": callback("r", row["change_id"], h)},
            ]
        ]
    }


def undo_markup(row) -> dict:
    return {
        "inline_keyboard": [
            [{"text": "Undo", "callback_data": callback("u", row["change_id"], row["payload_sha256"])}]
        ]
    }


def post_card(db, row, chat_id: int, thread_id: int | None, conversation_id: int | None) -> int:
    """Queue the change's card from Pilot with [Approve] [No]."""
    from agent_harbor.agents import pilot_says

    return db.enqueue_outbound(
        chat_id,
        thread_id,
        pilot_says(card_text(db, row)),
        conversation_id,
        None,
        "settings:card",
        reply_markup=card_markup(row),
    )


def _too_old(row, now: datetime) -> bool:
    return (now - _parse(row["created_at"])).total_seconds() > PENDING_TTL_S


def _done_text(key: str, old_raw, new_raw) -> str:
    m = re.fullmatch(r"agent\.(.+)\.name", key)
    if m:
        return f"Done: {_shown(old_raw)} is {_shown(new_raw)} now."
    return f"Done: {_label(key)} is {_shown(new_raw)} now."


def decide(db, change_id: int, approve: bool, user_id, chat_id, chat_type, hprefix: str) -> Decision:
    """One Approve / No tap. Only an approver of the row's person, in his private chat, with the
    button's hash prefix matching the stored change; single use; 24 h. Every refusal is audited."""
    actor = f"telegram:{user_id}"
    op = "setting.change" if approve else "setting.reject"
    ent = f"setting_change:{change_id}"
    row = _change(db, change_id)
    if row is None:
        db.audit(actor, op, "refused", entity=ent, metadata={"reason": "no such change"})
        return Decision("Unknown change.", False)
    if not _allowed(db, row, user_id, chat_id, chat_type):
        db.audit(actor, op, "refused", entity=ent, metadata={"reason": "user not allowed"})
        return Decision("Not allowed.", False)
    if row["payload_sha256"] != payload_hash(row) or not row["payload_sha256"].startswith(hprefix or "-"):
        db.audit(actor, op, "refused", entity=ent, metadata={"reason": "hash mismatch"})
        return Decision("This button does not match the change; nothing done.", False)
    if row["status"] != "pending":
        return Decision(f"Already {row['status']}.", False)
    now = db.now()
    old_display = row["old_value"] if row["old_value"] is not None else _dump(default_display(row["key"]))
    with db.tx() as c:
        again = c.execute("SELECT * FROM setting_change WHERE change_id=?", (change_id,)).fetchone()
        if again["status"] != "pending":
            return Decision(f"Already {again['status']}.", False)
        if _too_old(again, db.clock()):
            c.execute(
                "UPDATE setting_change SET status='expired', decided_at=? WHERE change_id=?", (now, change_id)
            )
            db.audit(actor, op, "expired", entity=ent)
            return Decision("This request is older than 24 h and has expired; ask again.", False)
        if not approve:
            c.execute(
                "UPDATE setting_change SET status='rejected', decided_by=?, decided_at=? WHERE change_id=?",
                (actor, now, change_id),
            )
            db.audit(actor, op, "ok", entity=ent, metadata={"key": row["key"]})
            return Decision(f"OK, {_label(row['key'])} stays as it is.", True, change_id)
        cur = c.execute(
            "SELECT * FROM setting WHERE person=? AND scope=? AND key=?",
            (row["person"], row["scope"], row["key"]),
        ).fetchone()
        if (cur["value"] if cur else None) != row["old_value"]:  # changed since the card was made
            c.execute(
                "UPDATE setting_change SET status='rejected', decided_by=?, decided_at=? WHERE change_id=?",
                (actor, now, change_id),
            )
            db.audit(actor, op, "stale", entity=ent, metadata={"key": row["key"]})
            return Decision("That setting changed since this card; nothing done. Ask again.", False)
        _put(c, row["person"], row["scope"], row["key"], row["new_value"], change_id, cur, now)
        c.execute(
            "UPDATE setting_change SET status='applied', decided_by=?, decided_at=? WHERE change_id=?",
            (actor, now, change_id),
        )
        db.audit(
            actor,
            "setting.change",
            "ok",
            entity=ent,
            metadata={"key": row["key"], "person": row["person"], "scope": row["scope"]},
        )
    invalidate()
    return Decision(_done_text(row["key"], old_display, row["new_value"]), True, change_id, undo_markup(row))


def _put(c: sqlite3.Connection, person, scope, key, raw_value, change_id, cur, now) -> None:
    """Set (raw JSON) or, for a JSON null, delete the row (back to the default)."""
    if raw_value is None or raw_value == "null":
        c.execute("DELETE FROM setting WHERE person=? AND scope=? AND key=?", (person, scope, key))
        return
    version = int(cur["version"]) + 1 if cur else 1
    c.execute(
        "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
        " VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT (person, scope, key) DO UPDATE SET value=excluded.value, version=excluded.version,"
        " change_id=excluded.change_id, updated_at=excluded.updated_at",
        (person, scope, key, raw_value, version, int(change_id), now),
    )


def undo(db, change_id: int, user_id, chat_id, chat_type, hprefix: str | None) -> Decision:
    """[Undo]: back to the value before `change_id`, at once (no second tap, design 7.2). Only the
    change that set the current value can be undone (a newer one: undo that first)."""
    actor = f"telegram:{user_id}"
    ent = f"setting_change:{change_id}"
    row = _change(db, change_id)
    if row is None:
        db.audit(actor, "setting.undo", "refused", entity=ent, metadata={"reason": "no such change"})
        return Decision("Unknown change.", False)
    if not _allowed(db, row, user_id, chat_id, chat_type):
        db.audit(actor, "setting.undo", "refused", entity=ent, metadata={"reason": "user not allowed"})
        return Decision("Not allowed.", False)
    if hprefix is not None and not row["payload_sha256"].startswith(hprefix):
        db.audit(actor, "setting.undo", "refused", entity=ent, metadata={"reason": "hash mismatch"})
        return Decision("This button does not match the change; nothing done.", False)
    now = db.now()
    with db.tx() as c:
        row = c.execute("SELECT * FROM setting_change WHERE change_id=?", (change_id,)).fetchone()
        if row["status"] == "undone":
            return Decision("Already undone.", False)
        if row["status"] != "applied":
            return Decision(f"That change is {row['status']}; nothing to undo.", False)
        cur = c.execute(
            "SELECT * FROM setting WHERE person=? AND scope=? AND key=?",
            (row["person"], row["scope"], row["key"]),
        ).fetchone()
        current_change = int(cur["change_id"]) if cur else None
        if current_change != int(change_id):
            return Decision("A newer change of this setting exists; undo that one first.", False)
        back = row["old_value"]  # None: no row before, back to the default
        new = {
            "person": row["person"],
            "scope": row["scope"],
            "key": row["key"],
            "old_value": row["new_value"],
            "new_value": back if back is not None else "null",
            "requested_by": actor,
            "created_at": now,
        }
        h = payload_hash(new)
        nid = int(
            c.execute(
                "INSERT INTO setting_change (person, scope, key, old_value, new_value, payload_sha256,"
                " status, requested_by, origin, decided_by, decided_at, undo_of, created_at)"
                " VALUES (?,?,?,?,?,?, 'applied', ?, 'undo', ?, ?, ?, ?)",
                (
                    new["person"],
                    new["scope"],
                    new["key"],
                    new["old_value"],
                    new["new_value"],
                    h,
                    actor,
                    actor,
                    now,
                    int(change_id),
                    now,
                ),
            ).lastrowid
        )
        _put(c, row["person"], row["scope"], row["key"], back, nid, cur, now)
        c.execute("UPDATE setting_change SET status='undone' WHERE change_id=?", (change_id,))
        db.audit(
            actor,
            "setting.undo",
            "ok",
            entity=ent,
            metadata={"key": row["key"], "undo_change": nid, "person": row["person"], "scope": row["scope"]},
        )
    invalidate()
    shown = _shown(back) if back is not None else _shown(_dump(default_display(row["key"])))
    return Decision(f"Undone: {_label(row['key'])} is {shown} again.", True, nid)


def expire(c, now: datetime | None = None) -> int:
    """Pending changes older than 24 h -> expired (their buttons then do nothing)."""
    if now is None:
        now = c.clock() if hasattr(c, "clock") else datetime.now(UTC)
    cutoff = (now - timedelta(seconds=PENDING_TTL_S)).astimezone(UTC).strftime(_TS)
    stamp = now.astimezone(UTC).strftime(_TS)

    def fn(conn):
        return conn.execute(
            "UPDATE setting_change SET status='expired', decided_at=?"
            " WHERE status='pending' AND created_at < ?",
            (stamp, cutoff),
        ).rowcount

    try:
        return int(_db.write(c, fn))
    except sqlite3.Error:
        return 0


def expire_hourly(co, now=None) -> int:
    """awareness hook (hooks.HOOKS 'settings_expire')."""
    return expire(co.db, now)


def history(c, person: str, scope: str, limit: int = 10) -> list:
    return _rows(
        c,
        "SELECT * FROM setting_change WHERE person=? AND scope=? ORDER BY change_id DESC LIMIT ?",
        (person, scope, int(limit)),
    )


def undoable(c, row) -> bool:
    """An applied change that set the current value."""
    if row["status"] != "applied":
        return False
    cur = _rows(
        c,
        "SELECT change_id FROM setting WHERE person=? AND scope=? AND key=?",
        (row["person"], row["scope"], row["key"]),
    )
    return bool(cur) and int(cur[0][0]) == int(row["change_id"])


def keys_for_show() -> list[str]:
    """The concrete keys /settings lists (A4b: the access keys too; autonomy.<type> and
    tools.<name>.enabled are shown when he set them, `/settings set` changes any of them)."""
    from agent_harbor import agents

    out = []
    for aid in agents.AGENTS:
        out += [f"agent.{aid}.name", f"agent.{aid}.emoji", f"agent.{aid}.role"]
    for k in REG.KEYS:
        if "<" in k.key or k.key.startswith(REG.NOT_YET):
            continue
        out.append(k.key)
    return out


def _who(by: str | None) -> str:
    if not by:
        return "?"
    return "you" if by.startswith("telegram:") else by


def show_lines(c, person: str, scope: str, keys: list[str] | None = None) -> list[str]:
    """One line per key: 'quiet_hours: 23:00-07:00 (changed 2026-10-28 by you)' or '(default)'."""
    rows = {
        r["key"]: r
        for r in _rows(
            c,
            "SELECT s.key, s.updated_at, ch.requested_by FROM setting s LEFT JOIN setting_change ch"
            " ON ch.change_id = s.change_id WHERE s.person=? AND s.scope=?",
            (person, scope),
        )
    }
    out = []
    if keys is None:  # task 0085: his autonomy.<type> / tools.<name>.enabled rows too
        keys = keys_for_show()
        keys += sorted(k for k in rows if k not in keys and REG.lookup(k) is not None)
    for k in keys:
        v = current_display(c, person, scope, k)
        r = rows.get(k)
        src = f"changed {str(r['updated_at'])[:10]} by {_who(r['requested_by'])}" if r else "default"
        out.append(f"{k}: {_shown(_dump(v))} ({src})")
    return out


def history_line(row) -> str:
    if row["undo_of"]:
        what = f"undo of #{row['undo_of']}, back to {_shown(row['new_value'])}"
    else:
        what = f"{_shown(row['old_value'])} -> {_shown(row['new_value'])}"
    return f"#{row['change_id']} {str(row['created_at'])[:10]} {row['key']}: {what} ({row['status']})"


# ---- engine ops (setting_propose, setting_show) ---------------------------------------------------


class SettingProposeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    key: str = Field(
        max_length=80,
        description="The setting: agent.<agent_id>.name|emoji|role (agent ids: mini-worker, macbook-worker), "
        "coordinator.name|emoji, tone, language, timezone, quiet_hours (HH:MM-HH:MM), morning_brief.time, "
        "morning_brief.mode, week_brief.time ('Sun 17:00'), weekly_review.time, push.max_per_hour, "
        "push.max_per_day, push.pushover_copy, models.<role> (sonnet|opus), "
        "budget.api_monthly_usd (fast path API budget, USD/month), budget.api_monthly_credit_usd, "
        "memory.auto_learn, access.drive.personal|work (full|read|off: 'make work Drive read only' = "
        "access.drive.work read), access.calendar.write|reminders.write|contacts.write (true|false), "
        "autonomy.reminder|calendar_event (silent|tell; sending email always asks), "
        "tools.<tool name>.enabled (true|false).",
    )
    value: str | int | bool | list[str] = Field(description="The new value.")
    reason: str = Field(default="", max_length=200, description="Why, in his words (optional).")


class SettingShowArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    key: str | None = Field(default=None, max_length=80, description="One setting, or all when empty.")


ARGS: dict = {"setting_propose": SettingProposeArgs, "setting_show": SettingShowArgs}


def engine_op(desk, ctx, op: str, a):
    """setting_* engine ops. setting_show -> (text, data); setting_propose -> the plan dict."""
    from agent_harbor.engine.act import Refused

    person, scope = ctx.owner, ctx.scope
    if op == "setting_show":
        keys = None
        if a.key:
            if REG.lookup(a.key) is None:
                raise Refused(f"{a.key} is not a setting")
            keys = [a.key]
        lines = show_lines(desk.db, person, scope, keys)
        return "\n".join(lines), {"settings": lines}
    if op != "setting_propose":
        raise Refused(f"{op} is not a settings operation")
    if ctx.origin not in PROPOSE_ORIGINS:  # T3 text never becomes a setting: only his messages
        raise Refused("only Owner's own messages can propose a setting change")
    try:
        value = check(a.key, a.value)
    except ValueError as e:
        raise Refused(str(e)) from None
    payload = {"key": a.key, "value": value}
    # design 7.1: 'telegram:<id>' for his words, else the agent that asked in his chat
    uid = min(approvers(desk.db, person, scope), default=None)
    requested_by = f"telegram:{uid}" if ctx.by_owner and uid is not None else ctx.caller

    def run():
        row = propose(
            desk.db,
            person,
            scope,
            a.key,
            value,
            requested_by=requested_by,
            origin=ctx.origin,
        )
        conv = desk.db.conversation(ctx.conversation_id) if ctx.conversation_id else None
        if conv is not None:
            post_card(
                desk.db, row, conv["chat_id"], conv["message_thread_id"] or None, conv["conversation_id"]
            )
        return (
            f"Proposed setting change #{row['change_id']} ({a.key} -> {_shown(row['new_value'])}). "
            "Owner approves it with one tap on the card; nothing changes until then.",
            {"change_id": row["change_id"]},
            None,
            f"setting_change:{row['change_id']}",
        )

    return {"payload": payload, "target": "settings", "decision": "silent", "run": run}
