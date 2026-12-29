"""Flights and reservations, the flight status monitor and fare watches (handoff 2026-10-29
section 5 item 5 S2; contract by N0 0099, filled by S2 0113). Tables `trip`, `trip_segment`,
`reservation`, `fare_watch`, `fare_price`, `travel_cursor` (0045). Confirmation codes never in
Pushover, logs, previews, signals, summaries or cards (travel_extract.mask). Never books or pays.

Coordinator side, plain code (CLAUDE.md Rule 1: no model, no process, no HTTP here). Every model,
mail, browser and harbor-mac step is ONE worker step: an owner step of preview kind `travel_scan`
(deliver "telegram", awareness/preview.py) whose lease args carry `op` (scan | status | fare |
calendar_add); the worker side is travel_worker.py. Its result comes back to `preview_delivered`
(intake) and is then scrubbed (SCRUB_RESULT_KINDS), so no code stays in task or execution rows.

Contract (signatures fixed by N0):

    scan(c, person, scope, *, backfill=False) -> Result
        queue one scan step now (c = the coordinator); backfill=True starts the 12-month backfill
        over (dedupe makes a re-read harmless).
    scan_tick(co, now)      daily 05:00 (hook `travel_scan`): the incremental scan; while the
                            backfill (12 months back, all future bookings in it) is not done, the
                            steps chain on completion with no daily cap (task 0143b). Loop
                            detection: a step that moved no cursor stops the chain.
    tick(co, now)           every 900 s (hook `travel`): trip states; flight status steps from
                            24 h before departure (bounded); the daily fare check; expired
                            watches; calendar proposal cards and the one backfill summary (held
                            to 07:40, never in quiet hours).
    attention_signals(co, now)   attention.PRODUCERS `travel`: the check-in nudge when check-in
                            opens (travel.checkin_hours before departure, default 24), urgency
                            `now` with due_at = departure, so A7's quiet-hours exceptions apply
                            (within 12 h, or before 09:00 tomorrow).
    summary_items(c, person, scope, kind, now, tz)   the "Travel" section (DB only). Destination
                            weather lines come from W1's provider (weather.summary_items reads the
                            trip table through its destination contract), not duplicated here.

Change, cancellation, delay, gate and fare signals are submitted at intake
(attention.submit_all). The first backfill pass is a silent baseline: no change or cancellation
signal for what it reads. Proposed actions (check in, add to calendar, a fare to decide on) go to
the Family Action Tracker (action_tracker.create, origin "travel", idempotent on origin_ref).

Engine ops (catalog: Shelly, personal scopes): `trip_list`, `trip_show`, `fare_watch_list`
(read); `fare_watch_create`, `fare_watch_cancel` (mutating). Preview kind: `travel_scan` (counts
only, no codes, nothing written, cursor untouched).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from agent_harbor import travel_extract as TX
from agent_harbor import travel_monitor as TM
from agent_harbor.awareness import _db
from agent_harbor.awareness._contract import Result

log = logging.getLogger("agent_harbor.travel")

AVAILABLE_OPS: frozenset[str] = frozenset(
    {"trip_list", "trip_show", "fare_watch_list", "fare_watch_create", "fare_watch_cancel"}
)
PREVIEW_KINDS: frozenset[str] = frozenset({"travel_scan"})
SCRUB_RESULT_KINDS: frozenset[str] = frozenset({"travel_scan"})  # results carry codes: scrubbed
SWITCH = "travel"
KIND = "travel_scan"
BACKFILL_DAYS = 366
STATUS_FROM_H = TM.STATUS_FROM_H
CHECKIN_DEFAULT_H = 24
CALENDAR_LOOKAHEAD_DAYS = 14  # = the calendar watch window: only there can "not in the calendar" be known
CARD_AT = "07:40"
MAX_CARDS_PER_TICK = 3
CB = "tv:"
OUT_CARD = "travel:calendar"
OUT_LINE = "travel"
MARK_SUMMARY = "travel.backfill.summary"
OPEN_TASK = ("queued", "leased", "running")
ACTOR = "travel"


# ---- small helpers ----------------------------------------------------------------------------------


def _switch_on() -> bool:
    from agent_harbor.awareness import switches as SW

    return SW.enabled(SWITCH)


def _now_s(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _p(s) -> datetime | None:
    return TX.parse_iso(s)


def _j(s, default):
    try:
        v = json.loads(s) if isinstance(s, str) else s
    except ValueError:
        return default
    return v if isinstance(v, type(default)) else default


def _clock(db) -> datetime:
    return db.clock() if hasattr(db, "clock") else datetime.now(UTC)


def _owners(co) -> list[tuple[str, str, int]]:
    """(person, scope, telegram user) of each scope's owner, resolved once from his Telegram user
    and checked with profile.person_of_scope (today: the owner)."""
    from agent_harbor import profile as PF

    try:
        uid = int(co.cfg.authorized_user_id)
    except (TypeError, ValueError, AttributeError):
        return []
    person = PF.ProfileStore(co.db).person_for_user(uid)
    if not person:
        return []
    scope = f"personal:{person}"
    with co.db.tx() as c:
        if PF.person_of_scope(c, scope) != person:
            return []
    return [(person, scope, uid)]


def _tz(c, person: str, scope: str, cfg=None) -> str:
    from agent_harbor.awareness import attention as AT

    return AT.tz_for(c, person, scope, cfg)


def checkin_hours(c, person: str, scope: str) -> int:
    from agent_harbor.awareness import attention as AT

    v = AT.setting(c, person, scope, "travel.checkin_hours", CHECKIN_DEFAULT_H)
    try:
        v = int(v)
    except (TypeError, ValueError):
        return CHECKIN_DEFAULT_H
    return v if 1 <= v <= 72 else CHECKIN_DEFAULT_H


def _city(airport: str) -> str:
    return TX.AIRPORTS.get(str(airport or ""), ("", str(airport or "")))[1]


def _local_str(iso: str | None, tz: str | None, fmt: str = "%a %b {day} %H:%M") -> str:
    """Local wall time at the place: 'Fri Feb 12 07:10' ({day} = the day without a leading 0)."""
    d = _p(iso)
    if d is None:
        return "?"
    z = TX.zone(tz)
    loc = d.astimezone(z) if z else d
    return loc.strftime(fmt).replace("{day}", str(loc.day))


def _seg_label(s) -> str:
    return f"{s['carrier']} {s['number']}"


# ---- steps (owner steps of preview kind travel_scan) ------------------------------------------------


def steps(db, person: str, scope: str, op: str | None = None, since: str | None = None) -> list[tuple]:
    from agent_harbor.awareness import preview as PV

    sql = "SELECT * FROM task WHERE capability_class=? AND prompt LIKE ?"
    args: list = [PV.PREVIEW_CLASS, f'%"{PV.SPEC_KEY}": "{KIND}"%']
    if since:
        sql += " AND created_at >= ?"
        args.append(since)
    out = []
    for t in db.query(sql + " ORDER BY task_id", tuple(args)):
        spec = PV.spec_of(t)
        if not spec or spec.get("deliver") != PV.DELIVER_OWNER:
            continue
        if spec["person"] != person or spec["scope"] != scope:
            continue
        if op is not None and (spec.get("args") or {}).get("op") != op:
            continue
        out.append((t, spec))
    return out


def _open(db, person, scope, op) -> bool:
    return any(t["status"] in OPEN_TASK for t, _ in steps(db, person, scope, op))


def enqueue(db, cfg, person: str, scope: str, op: str, **extra) -> int:
    """One owner step (deliver telegram -> preview_delivered). Args are code-made, never model text."""
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.act import DEFAULT_CALLER
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI

    spec = {
        PV.SPEC_KEY: KIND,
        "args": {"op": op, **{k: str(v) for k, v in extra.items()}},
        "deliver": PV.DELIVER_OWNER,
        "person": person,
        "scope": scope,
        "caller": DEFAULT_CALLER,
    }
    chat = int(cfg.authorized_user_id)
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(
        conv, json.dumps(spec, sort_keys=True), MINI, kind="chat", capability_class=PV.PREVIEW_CLASS
    )
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
    db.audit("coordinator", "travel.step", "queued", entity=f"task:{tid}", metadata={"op": op})
    return tid


def scan(c, person: str, scope: str, *, backfill: bool = False) -> Result:
    """Queue one scan step now. `c`: the coordinator (db and cfg)."""
    db, cfg = getattr(c, "db", None), getattr(c, "cfg", None)
    if db is None or cfg is None:
        return Result(False, "travel.scan needs the coordinator")
    if not _switch_on():
        return Result(False, "travel is switched off")
    from agent_harbor import profile as PF

    with db.tx() as conn:
        if PF.person_of_scope(conn, scope) != person:
            return Result(False, f"no person {person} in {scope}")
        if backfill:
            conn.execute("DELETE FROM travel_cursor WHERE person=? AND scope=?", (person, scope))
    if _open(db, person, scope, "scan"):
        return Result(True, "a travel scan is already queued", {"queued": False})
    tid = enqueue(db, cfg, person, scope, "scan")
    return Result(True, f"travel scan queued (task {tid})", {"task_id": tid, "queued": True})


def _cursor_rows(c, person, scope) -> list:
    return _db.rows(c, "SELECT * FROM travel_cursor WHERE person=? AND scope=?", (person, scope))


def backfill_done(c, person, scope) -> bool:
    rows = _cursor_rows(c, person, scope)
    return bool(rows) and all(r["backfill_done_at"] for r in rows)


def scan_tick(co, now) -> None:
    """Daily 05:00: the incremental scan (or the next backfill step)."""
    for person, scope, _uid in _owners(co):
        try:
            if _open(co.db, person, scope, "scan"):
                continue
            enqueue(co.db, co.cfg, person, scope, "scan")
        except Exception:  # noqa: BLE001 - one scope must not stop the others
            log.exception("travel scan tick failed for %s", scope)


# ---- lease data (inside lease_next's transaction) ---------------------------------------------------


def _due_segments(c, person, scope, now: datetime) -> list[dict]:
    out = []
    lo = _now_s(now - timedelta(hours=TM.STATUS_UNTIL_AFTER_H + 24))
    hi = _now_s(now + timedelta(hours=TM.STATUS_FROM_H))
    for r in _db.rows(
        c,
        "SELECT s.* FROM trip_segment s LEFT JOIN trip t ON t.trip_id = s.trip_id WHERE s.person=? AND"
        " s.scope=? AND s.kind='flight' AND s.status NOT IN ('cancelled','arrived')"
        " AND (t.status IS NULL OR t.status != 'cancelled') ORDER BY s.segment_id",
        (person, scope),
    ):
        d = _p(r["depart_at"])
        if d is None or not (lo <= _now_s(d) <= hi):
            continue
        row = dict(r)
        row["status_detail"] = _j(r["status_detail"], {})
        row["depart_at"] = _now_s(d)
        if r["arrive_at"]:
            row["arrive_at"] = _now_s(_p(r["arrive_at"]))
        if TM.status_due(row, now):
            out.append(row)
    return out


def _due_watches(c, person, scope, now: datetime) -> list[dict]:
    return [
        dict(r)
        for r in _db.rows(
            c, "SELECT * FROM fare_watch WHERE person=? AND scope=? AND status='active'", (person, scope)
        )
        if TM.fare_due(dict(r), now)
    ]


def calendar_events(c, person, scope, trip_id: int) -> list[dict]:
    """The events his [Add to calendar] writes: one per flight (code-made; no code in them)."""
    out = []
    for s in _db.rows(
        c,
        "SELECT * FROM trip_segment WHERE trip_id=? AND person=? AND scope=? AND status != 'cancelled'"
        " ORDER BY depart_at",
        (trip_id, person, scope),
    ):
        dep = _p(s["depart_at"])
        arr = _p(s["arrive_at"]) or (dep + timedelta(hours=2) if dep else None)
        if dep is None:
            continue
        key = hashlib.sha256(f"travel:cal:{person}:{scope}:{s['external_key']}".encode()).hexdigest()
        out.append(
            {
                "key": key,
                "segment_id": int(s["segment_id"]),
                "title": f"Flight {_seg_label(s)} {s['origin']} to {s['destination']}",
                "start": dep.isoformat(timespec="seconds"),
                "end": arr.isoformat(timespec="seconds"),
            }
        )
    return out


def preview_lease_data(c, spec: dict, now: datetime) -> dict:
    from agent_harbor.awareness import preview as PV

    person, scope = spec["person"], spec["scope"]
    owner_step = spec.get("deliver") == PV.DELIVER_OWNER
    if not _switch_on():
        return {"skip": "travel is switched off"}
    args = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    op = args.get("op") or "scan"
    if op == "scan":
        rows = _cursor_rows(c, person, scope)
        since = min((r["backfill_from"] for r in rows if r["backfill_from"]), default=None)
        since_d = _p(since) or now - timedelta(days=BACKFILL_DAYS)
        return {
            "cursors": {r["account"]: r["last_rowid"] for r in rows if r["last_rowid"] is not None},
            "since": since_d.timestamp(),
            "backfill": not (rows and all(r["backfill_done_at"] for r in rows)),
            "home_tz": _tz(c, person, scope),
        }
    if not owner_step:
        return {"skip": "only the scan has a preview"}
    if op == "status":
        segs = _due_segments(c, person, scope, now)
        return {
            "segments": [
                {
                    "id": s["segment_id"],
                    "carrier": s["carrier"],
                    "number": s["number"],
                    "depart_at": s["depart_at"],
                }
                for s in segs[:20]
            ]
        }
    if op == "fare":
        return {
            "watches": [
                {
                    k: w[k]
                    for k in (
                        "origin",
                        "destination",
                        "depart_from",
                        "depart_to",
                        "return_from",
                        "return_to",
                        "currency",
                    )
                }
                | {"id": w["watch_id"]}
                for w in _due_watches(c, person, scope, now)[:20]
            ]
        }
    if op == "calendar_add":
        try:
            tid = int(args.get("trip_id"))
        except (TypeError, ValueError):
            return {"skip": "no trip"}
        return {"trip_id": tid, "events": calendar_events(c, person, scope, tid)}
    return {"skip": "unknown travel step"}


def preview_run(cfg, eng: dict, tick=lambda: True) -> dict:
    import importlib

    return importlib.import_module("agent_harbor.travel_worker").run(cfg, eng, tick)


# ---- intake (coordinator, on completion) ------------------------------------------------------------


def preview_delivered(co, spec: dict, info: dict, ok: bool, rep: dict) -> None:
    if not ok:
        return
    try:
        body = json.loads(str(rep.get("text") or "{}"))
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        return
    op = (spec.get("args") or {}).get("op") or "scan"
    if not _switch_on():
        co.db.audit("coordinator", "travel.intake", "skipped", entity=f"task:{info['task_id']}")
        return
    try:
        if op == "scan":
            intake_scan(co, spec, int(info["task_id"]), body)
        elif op == "status":
            intake_status(co, spec, body)
        elif op == "fare":
            intake_fare(co, spec, body)
        elif op == "calendar_add":
            intake_calendar(co, spec, body)
    except Exception:  # noqa: BLE001 - logged without the payload (it may carry codes)
        log.error("travel intake %s failed (task %s)", op, info.get("task_id"))


def _signals_out(co, sigs: list) -> int:
    from agent_harbor.awareness import attention as AT

    return AT.submit_all(co, sigs, "travel") if sigs else 0


def _signal(row, *, category: str, ref: str, title: str, urgency: str, due_at=None, key="", why=""):
    from agent_harbor.awareness import attention as AT

    return AT.Signal(
        caller=row["caller"],
        scope=row["scope"],
        owner=row["owner"],
        person=row["person"],
        source="travel",
        category=category,
        ref=ref,
        title=title[: AT.MAX_TITLE],
        urgency=urgency,
        why=why,
        due_at=due_at,
        dedupe_key=key,
    )


def intake_scan(co, spec: dict, task_id: int, body: dict) -> dict:
    db = co.db
    person, scope, caller = spec["person"], spec["scope"], spec["caller"]
    from agent_harbor.engine import budget as B

    owner = B.owner_of(scope)
    now = _clock(db)
    with db.tx() as c:
        baseline = not backfill_done(c, person, scope)
    counts = {"new": 0, "updated": 0, "cancelled": 0, "dropped": 0}
    sigs: list = []
    records = body.get("records") if isinstance(body.get("records"), list) else []
    for rec in records[: TX.MAX_ITEMS]:
        if not isinstance(rec, dict):
            continue
        try:
            with db.tx() as c:
                got = apply_record(c, person, scope, caller, owner, rec, now)
        except (ValueError, KeyError, TypeError):
            counts["dropped"] += 1
            continue
        for k in ("new", "updated", "cancelled"):
            counts[k] += got.get(k, 0)
        if not baseline:
            sigs += got.get("signals", [])
    with db.tx() as c:
        before = _cursor_state(c, person, scope)
    _save_cursors(db, person, scope, body.get("cursors"), now)
    with db.tx() as c:
        progressed = _cursor_state(c, person, scope) != before
    n = _signals_out(co, sigs)
    db.audit(
        "coordinator",
        "travel.intake",
        "ok",
        entity=f"task:{task_id}",
        metadata={**counts, "signals": n, "baseline": baseline, "counts": body.get("counts")},
    )
    with db.tx() as c:
        done = backfill_done(c, person, scope)
    # task 0143b: the next backfill page right away, no daily cap. Loop detection (not a cap): a
    # step that moved no cursor made no progress, so it does not chain (the daily tick retries).
    if not done and body.get("cursors") and not body.get("skipped") and progressed:
        enqueue(db, co.cfg, person, scope, "scan")
    return counts


def _cursor_state(c, person, scope) -> list:
    """The cursors as comparable tuples (progress check for the backfill chain)."""
    return sorted(
        (r["account"], r["last_rowid"], r["backfill_done_at"]) for r in _cursor_rows(c, person, scope)
    )


def _save_cursors(db, person, scope, cursors, now: datetime) -> None:
    if not isinstance(cursors, dict):
        return
    stamp = _now_s(now)
    since = _now_s(now - timedelta(days=BACKFILL_DAYS))
    with db.tx() as c:
        for acct, v in list(cursors.items())[:20]:
            if not isinstance(acct, str) or not isinstance(v, dict):
                continue
            rowid = v.get("last_rowid")
            rowid = rowid if isinstance(rowid, int) and not isinstance(rowid, bool) else None
            c.execute(
                "INSERT INTO travel_cursor (person, scope, account, backfill_from, backfill_done_at,"
                " last_received_at, last_rowid, updated_at) VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT (person, scope, account) DO UPDATE SET"
                " last_rowid=COALESCE(excluded.last_rowid, travel_cursor.last_rowid),"
                " backfill_done_at=COALESCE(travel_cursor.backfill_done_at, excluded.backfill_done_at),"
                " last_received_at=excluded.last_received_at, updated_at=excluded.updated_at",
                (person, scope, acct[:200], since, stamp if v.get("done") else None, stamp, rowid, stamp),
            )


def _refs(old: str | None, add: str) -> str:
    refs = _j(old, [])
    if add and add not in refs:
        refs.append(add)
    return json.dumps(refs[-20:])


def _new_trip(c, person, scope, caller, owner, title, now_s) -> int:
    cur = c.execute(
        "INSERT INTO trip (caller, scope, owner, person, title, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (caller, scope, owner, person, title[:200], now_s, now_s),
    )
    return int(cur.lastrowid)


def _code_eq(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and re.sub(r"\s+", "", a).upper() == re.sub(r"\s+", "", b).upper()


def _trip_by_code(c, person, scope, code: str) -> int | None:
    if not code:
        return None
    for table in ("trip_segment", "reservation"):
        for r in _db.rows(
            c,
            f"SELECT trip_id, confirmation_code FROM {table} WHERE person=? AND scope=?"
            " AND trip_id IS NOT NULL AND confirmation_code IS NOT NULL",
            (person, scope),
        ):
            if _code_eq(r["confirmation_code"], code):
                return int(r["trip_id"])
    return None


def _trip_overlapping(c, person, scope, start: datetime | None) -> int | None:
    if start is None:
        return None
    for t in _db.rows(
        c,
        "SELECT trip_id, start_at, end_at FROM trip WHERE person=? AND scope=?"
        " AND status IN ('planned','active') ORDER BY start_at",
        (person, scope),
    ):
        a, b = _p(t["start_at"]), _p(t["end_at"]) or _p(t["start_at"])
        if a and b and a - timedelta(days=1) <= start <= b + timedelta(days=1):
            return int(t["trip_id"])
    return None


def apply_record(c, person, scope, caller, owner, rec: dict, now: datetime) -> dict:
    """One checked record into the tables (dedupe by confirmation and segment). Returns counts and
    the signals to send when this is not the baseline."""
    stamp = _now_s(now)
    code = re.sub(r"\s+", "", str(rec.get("confirmation") or ""))[:40] or None
    src = str(rec.get("msg_id") or "")[:300]
    action = rec.get("action")
    if action not in TX.ACTIONS:
        raise ValueError("action")
    out: dict = {"new": 0, "updated": 0, "cancelled": 0, "signals": []}
    if rec.get("kind") == "flight":
        return _apply_flight(c, person, scope, caller, owner, rec, code, src, action, now, stamp, out)
    return _apply_reservation(c, person, scope, caller, owner, rec, code, src, action, now, stamp, out)


def _seg_rows_for(c, person, scope, code, keys) -> list:
    rows = []
    for r in _db.rows(c, "SELECT * FROM trip_segment WHERE person=? AND scope=?", (person, scope)):
        if (code and _code_eq(r["confirmation_code"], code)) or (r["external_key"] in keys):
            rows.append(r)
    return rows


def _apply_flight(c, person, scope, caller, owner, rec, code, src, action, now, stamp, out) -> dict:
    segs = [s for s in rec.get("segments") or [] if isinstance(s, dict)]
    keys = {str(s.get("key")) for s in segs}
    if action == "cancelled":
        for r in _seg_rows_for(c, person, scope, code, keys):
            if r["status"] == "cancelled":
                continue
            c.execute(
                "UPDATE trip_segment SET status='cancelled', source_refs=?, updated_at=? WHERE segment_id=?",
                (_refs(r["source_refs"], src), stamp, r["segment_id"]),
            )
            out["cancelled"] += 1
            dep = _p(r["depart_at"])
            if dep and dep > now:
                out["signals"].append(
                    _signal(
                        {"caller": caller, "scope": scope, "owner": owner, "person": person},
                        category="travel:cancelled",
                        ref=f"segment:{r['segment_id']}",
                        title=f"Flight {_seg_label(r)} {r['origin']} to {r['destination']} on "
                        f"{_local_str(r['depart_at'], r['depart_tz'], '%a %b {day}')} was cancelled.",
                        urgency="today",
                        due_at=_now_s(dep),
                        key=f"travel:cancel:seg:{r['segment_id']}",
                    )
                )
        for tid in {r["trip_id"] for r in _seg_rows_for(c, person, scope, code, keys) if r["trip_id"]}:
            _close_or_refresh(c, int(tid), now, stamp)
        # a cancellation that names a code may also close a hotel or car of the same booking
        if code:
            _cancel_reservations(c, person, scope, caller, owner, code, None, src, now, stamp, out)
        return out
    tid = _trip_by_code(c, person, scope, code)
    for s in segs:
        if tid is None:
            hit = _db.rows(
                c,
                "SELECT trip_id FROM trip_segment WHERE person=? AND scope=? AND external_key=?",
                (person, scope, s["key"]),
            )
            tid = int(hit[0]["trip_id"]) if hit and hit[0]["trip_id"] else None
    if tid is None:
        tid = _new_trip(c, person, scope, caller, owner, "Trip", stamp)
    hours = checkin_hours(c, person, scope)
    for s in segs:
        dep = _p(s["depart_at"])
        opens = _now_s(TX.checkin_opens(dep, hours))
        row = _db.rows(
            c,
            "SELECT * FROM trip_segment WHERE person=? AND scope=? AND external_key=?",
            (person, scope, s["key"]),
        )
        prev = row[0] if row else None
        if prev is None and action == "changed":
            # the same flight moved to another day, or the same route on a new flight number
            for r in _seg_rows_for(c, person, scope, code, set()):
                if r["status"] == "cancelled":
                    continue
                same_flight = r["carrier"] == s["carrier"] and r["number"] == s["number"]
                same_route = r["origin"] == s["origin"] and r["destination"] == s["destination"]
                if same_flight or same_route:
                    prev = r
                    break
        fields = (
            s["carrier"],
            s["number"],
            s["origin"],
            s["destination"],
            s["depart_at"],
            s["depart_tz"],
            s.get("arrive_at"),
            s.get("arrive_tz"),
        )
        if prev is None:
            c.execute(
                "INSERT INTO trip_segment (trip_id, person, scope, kind, carrier, number, origin,"
                " destination, depart_at, depart_tz, arrive_at, arrive_tz, confirmation_code, passengers,"
                " seat, status,"
                " checkin_opens_at, external_key, source_refs, created_at, updated_at)"
                " VALUES (?,?,?, 'flight', ?,?,?,?,?,?,?,?,?,?,?, 'scheduled', ?,?,?,?,?)",
                (
                    tid,
                    person,
                    scope,
                    *fields,
                    code,
                    json.dumps(s.get("passengers") or []),
                    s.get("seat") or None,
                    opens,
                    s["key"],
                    json.dumps([src] if src else []),
                    stamp,
                    stamp,
                ),
            )
            out["new"] += 1
            continue
        moved = _p(prev["depart_at"]) != dep or (
            s.get("arrive_at") and _p(prev["arrive_at"]) != _p(s.get("arrive_at"))
        )
        status = prev["status"]
        if moved or (prev["carrier"], prev["number"]) != (s["carrier"], s["number"]):
            status = "changed"
        elif status == "cancelled" and action == "booked":
            status = "scheduled"  # a rebooking of the same flight
        c.execute(
            "UPDATE trip_segment SET trip_id=?, carrier=?, number=?, origin=?, destination=?, depart_at=?,"
            " depart_tz=?, arrive_at=?, arrive_tz=?, confirmation_code=COALESCE(?, confirmation_code),"
            " passengers=?, seat=COALESCE(?, seat), status=?, checkin_opens_at=?,"
            " checkin_nudged_at=CASE WHEN ? THEN NULL ELSE checkin_nudged_at END, external_key=?,"
            " source_refs=?, updated_at=? WHERE segment_id=?",
            (
                tid,
                *fields,
                code,
                json.dumps(s.get("passengers") or _j(prev["passengers"], [])),
                s.get("seat") or None,
                status,
                opens,
                1 if moved else 0,
                s["key"],
                _refs(prev["source_refs"], src),
                stamp,
                prev["segment_id"],
            ),
        )
        out["updated"] += 1
        if status == "changed" and status != prev["status"] or moved:
            if dep > now:
                was = _local_str(prev["depart_at"], prev["depart_tz"])
                out["signals"].append(
                    _signal(
                        {"caller": caller, "scope": scope, "owner": owner, "person": person},
                        category="travel:changed",
                        ref=f"segment:{prev['segment_id']}",
                        title=f"Flight {s['carrier']} {s['number']} {s['origin']} to {s['destination']}"
                        " changed:"
                        f" now departs {_local_str(s['depart_at'], s['depart_tz'])} (was {was}).",
                        urgency="today",
                        due_at=_now_s(dep),
                        key=f"travel:change:seg:{prev['segment_id']}:{s['depart_at']}",
                    )
                )
    refresh_trip(c, tid, now, stamp, city=rec.get("destination_city") or "", src=src)
    return out


def _cancel_reservations(c, person, scope, caller, owner, code, key, src, now, stamp, out) -> None:
    for r in _db.rows(
        c, "SELECT * FROM reservation WHERE person=? AND scope=? AND status != 'cancelled'", (person, scope)
    ):
        if not ((code and _code_eq(r["confirmation_code"], code)) or (key and r["external_key"] == key)):
            continue
        c.execute(
            "UPDATE reservation SET status='cancelled', source_refs=?, updated_at=? WHERE reservation_id=?",
            (_refs(r["source_refs"], src), stamp, r["reservation_id"]),
        )
        out["cancelled"] += 1
        st = _p(r["start_at"])
        if st is None or st > now:
            out["signals"].append(
                _signal(
                    r,
                    category="travel:cancelled",
                    ref=f"reservation:{r['reservation_id']}",
                    title=f"Your {r['kind']} reservation at {r['name'][:80]}"
                    + (f" on {_local_str(r['start_at'], r['tz'], '%a %b {day}')}" if st else "")
                    + " was cancelled.",
                    urgency="today",
                    due_at=_now_s(st) if st else None,
                    key=f"travel:cancel:res:{r['reservation_id']}",
                )
            )
        if r["trip_id"]:
            _close_or_refresh(c, int(r["trip_id"]), now, stamp)


def _apply_reservation(c, person, scope, caller, owner, rec, code, src, action, now, stamp, out) -> dict:
    res = rec.get("reservation") if isinstance(rec.get("reservation"), dict) else {}
    kind = res.get("kind") if res.get("kind") in TX.RES_KINDS else "other"
    name = str(res.get("name") or "")[:120]
    start = _p(res.get("start_at"))
    key = TX.reservation_key(kind, code or "", name, start)
    if action == "cancelled":
        _cancel_reservations(c, person, scope, caller, owner, code, key, src, now, stamp, out)
        return out
    if not name:
        raise ValueError("name")
    prev = None
    for r in _db.rows(c, "SELECT * FROM reservation WHERE person=? AND scope=?", (person, scope)):
        if r["external_key"] == key or (code and _code_eq(r["confirmation_code"], code)):
            prev = r
            break
    tid = _trip_by_code(c, person, scope, code) or _trip_overlapping(c, person, scope, start)
    if tid is None and kind in ("hotel", "car") and start is not None:
        tid = _new_trip(c, person, scope, caller, owner, f"Stay at {name}", stamp)
    vals = (
        tid,
        kind,
        name,
        res.get("address") or None,
        res.get("start_at"),
        res.get("end_at"),
        res.get("tz"),
        res.get("party_size"),
        code,
        res.get("cancellation_terms"),
    )
    if prev is None:
        c.execute(
            "INSERT INTO reservation (trip_id, caller, scope, owner, person, kind, name, address, start_at,"
            " end_at, tz, party_size, confirmation_code, cancellation_terms, status, external_key,"
            " source_refs, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'booked', ?,?,?,?)",
            (
                vals[0],
                caller,
                scope,
                owner,
                person,
                *vals[1:],
                key,
                json.dumps([src] if src else []),
                stamp,
                stamp,
            ),
        )
        out["new"] += 1
    else:
        moved = _p(prev["start_at"]) != start or (
            res.get("end_at") and _p(prev["end_at"]) != _p(res.get("end_at"))
        )
        status = (
            "changed"
            if moved and action == "changed"
            else ("booked" if prev["status"] == "cancelled" else prev["status"])
        )
        c.execute(
            "UPDATE reservation SET trip_id=COALESCE(?, trip_id), kind=?, name=?,"
            " address=COALESCE(?, address), start_at=COALESCE(?, start_at),"
            " end_at=COALESCE(?, end_at), tz=COALESCE(?, tz),"
            " party_size=COALESCE(?, party_size), confirmation_code=COALESCE(?, confirmation_code),"
            " cancellation_terms=COALESCE(?, cancellation_terms), status=?, external_key=?, source_refs=?,"
            " updated_at=? WHERE reservation_id=?",
            (*vals, status, key, _refs(prev["source_refs"], src), stamp, prev["reservation_id"]),
        )
        out["updated"] += 1
        if moved and start and start > now:
            out["signals"].append(
                _signal(
                    prev,
                    category="travel:changed",
                    ref=f"reservation:{prev['reservation_id']}",
                    title=f"Your {kind} reservation at {name[:80]} changed: now "
                    f"{_local_str(res.get('start_at'), res.get('tz'))}.",
                    urgency="today",
                    due_at=_now_s(start),
                    key=f"travel:change:res:{prev['reservation_id']}:{res.get('start_at')}",
                )
            )
    if tid is not None:
        refresh_trip(c, tid, now, stamp, city=res.get("city") or rec.get("destination_city") or "", src=src)
    return out


def _main_destination(segs: list) -> str:
    """The trip's destination airport: one way = the last arrival; a round trip = the arrival before
    the longest stay on the ground."""
    if not segs:
        return ""
    if len(segs) == 1 or segs[0]["origin"] != segs[-1]["destination"]:
        return segs[-1]["destination"]
    best, gap = segs[0]["destination"], timedelta(0)
    for a, b in zip(segs, segs[1:], strict=False):
        arr, dep = _p(a["arrive_at"]) or _p(a["depart_at"]), _p(b["depart_at"])
        if arr and dep and dep - arr > gap:
            best, gap = a["destination"], dep - arr
    return best


def _fmt_span(a: datetime, b: datetime, tz: str | None) -> str:
    z = TX.zone(tz) or UTC
    la, lb = a.astimezone(z), b.astimezone(z)
    if la.date() == lb.date():
        return f"{la:%b} {la.day}"
    if la.month == lb.month:
        return f"{la:%b} {la.day}-{lb.day}"
    return f"{la:%b} {la.day}-{lb:%b} {lb.day}"


def refresh_trip(c, tid: int, now: datetime, stamp: str, *, city: str = "", src: str = "") -> None:
    """Span, title, destination, zone and state of a trip from its live segments and reservations."""
    t = _db.rows(c, "SELECT * FROM trip WHERE trip_id=?", (tid,))
    if not t:
        return
    t = t[0]
    segs = [
        dict(r)
        for r in _db.rows(
            c,
            "SELECT * FROM trip_segment WHERE trip_id=? AND status != 'cancelled' ORDER BY depart_at",
            (tid,),
        )
    ]
    segs.sort(key=lambda r: _p(r["depart_at"]) or now)
    ress = [
        dict(r)
        for r in _db.rows(c, "SELECT * FROM reservation WHERE trip_id=? AND status != 'cancelled'", (tid,))
    ]
    all_items = _db.rows(
        c,
        "SELECT 1 FROM trip_segment WHERE trip_id=? UNION ALL SELECT 1 FROM reservation WHERE trip_id=?",
        (tid, tid),
    )
    if all_items and not segs and not ress:
        c.execute("UPDATE trip SET status='cancelled', updated_at=? WHERE trip_id=?", (stamp, tid))
        return
    times = []
    for s in segs:
        times += [x for x in (_p(s["depart_at"]), _p(s["arrive_at"])) if x]
    for r in ress:
        times += [x for x in (_p(r["start_at"]), _p(r["end_at"])) if x]
    start, end = (min(times), max(times)) if times else (None, None)
    dest_ap = _main_destination(segs)
    dest = city or t["destination"] or (_city(dest_ap) if dest_ap else "")
    if not dest and ress:
        dest = ress[0]["name"]
    tz = (TX.AIRPORTS.get(dest_ap, ("",))[0] if dest_ap else "") or (
        ress[0]["tz"] if ress and ress[0]["tz"] else t["tz"]
    )
    if segs:
        title = f"{segs[0]['origin']} to {dest_ap or segs[-1]['destination']}"
        if dest:
            title += f" ({dest})"
    else:
        # recomputed from the rows every time (never appended to the stored title)
        stay = next((r for r in ress if r["kind"] in ("hotel", "car")), ress[0] if ress else None)
        title = f"Stay at {stay['name']}" if stay else "Trip"
    if start and end:
        title += f", {_fmt_span(start, end, tz)}"
    status = t["status"]
    if status != "cancelled":
        status = "done" if end and end < now else ("active" if start and start <= now else "planned")
    else:
        status = "planned" if end and end >= now else "done"  # a rebooked trip comes back
    c.execute(
        "UPDATE trip SET title=?, destination=?, start_at=?, end_at=?, tz=?, status=?, source_refs=?,"
        " updated_at=? WHERE trip_id=?",
        (
            title[:200],
            dest[:120] or None,
            _now_s(start) if start else None,
            _now_s(end) if end else None,
            tz or None,
            status,
            _refs(t["source_refs"], src),
            stamp,
            tid,
        ),
    )


def _close_or_refresh(c, tid: int, now: datetime, stamp: str) -> None:
    refresh_trip(c, tid, now, stamp)


# ---- status and fare intake -------------------------------------------------------------------------


def intake_status(co, spec: dict, body: dict) -> int:
    db = co.db
    person, scope = spec["person"], spec["scope"]
    now = _clock(db)
    stamp = _now_s(now)
    sigs = []
    statuses = body.get("statuses") if isinstance(body.get("statuses"), dict) else {}
    with db.tx() as c:
        for sid, res in list(statuses.items())[:20]:
            if not isinstance(res, dict):
                continue
            try:
                rows = _db.rows(
                    c,
                    "SELECT s.*, t.caller, t.owner FROM trip_segment s JOIN trip t ON t.trip_id = s.trip_id"
                    " WHERE s.segment_id=? AND s.person=? AND s.scope=?",
                    (int(sid), person, scope),
                )
            except (TypeError, ValueError):
                continue
            if not rows:
                continue
            r = rows[0]
            detail = _j(r["status_detail"], {})
            page = res.get("page") if isinstance(res.get("page"), dict) else None
            mail = res.get("mail") if isinstance(res.get("mail"), dict) else None
            got = page if page and (page.get("status") or page.get("gate")) else mail
            detail["checks"] = int(detail.get("checks") or 0) + 1
            detail["browser"] = str(res.get("browser") or "")[:40]
            status = r["status"]
            if got:
                new = {k: got.get(k) for k in ("status", "delay_min", "gate")}
                changes = TM.status_change(r["status"], detail, new)
                if new.get("status") in ("delayed", "cancelled", "departed", "arrived"):
                    status = new["status"]
                elif new.get("status") == "scheduled" and r["status"] == "delayed":
                    status = "scheduled"
                if new.get("gate"):
                    detail["gate"] = new["gate"]
                if new.get("delay_min") is not None:
                    detail["delay_min"] = new["delay_min"]
                detail["source"] = "page" if got is page else "mail"
                dep = _p(r["depart_at"])
                for cat, words in changes:
                    sigs.append(
                        _signal(
                            r,
                            category=cat,
                            ref=f"segment:{r['segment_id']}",
                            title=f"Flight {_seg_label(r)} {r['origin']} to {r['destination']}"
                            f" ({_local_str(r['depart_at'], r['depart_tz'])}): {words}.",
                            urgency="now",
                            due_at=_now_s(dep) if dep else None,
                            key=f"travel:{cat}:{r['segment_id']}:{words}",
                        )
                    )
            c.execute(
                "UPDATE trip_segment SET status=?, status_detail=?, last_status_check_at=?, updated_at=?"
                " WHERE segment_id=?",
                (status, json.dumps(detail, sort_keys=True), stamp, stamp, r["segment_id"]),
            )
            if status == "cancelled" and r["trip_id"]:
                refresh_trip(c, int(r["trip_id"]), now, stamp)
    return _signals_out(co, sigs)


def intake_fare(co, spec: dict, body: dict) -> int:
    db = co.db
    person, scope = spec["person"], spec["scope"]
    now = _clock(db)
    stamp = _now_s(now)
    sigs, proposals = [], []
    fares = body.get("fares") if isinstance(body.get("fares"), dict) else {}
    with db.tx() as c:
        for wid, res in list(fares.items())[:20]:
            if not isinstance(res, dict):
                continue
            try:
                rows = _db.rows(
                    c,
                    "SELECT * FROM fare_watch WHERE watch_id=? AND person=? AND scope=? AND status='active'",
                    (int(wid), person, scope),
                )
            except (TypeError, ValueError):
                continue
            if not rows:
                continue
            w = rows[0]
            price = res.get("price")
            if not isinstance(price, (int, float)) or isinstance(price, bool) or price <= 0:
                # browser not available yet / no price on the page: the day counts as checked, quietly
                c.execute(
                    "UPDATE fare_watch SET last_checked_at=?, updated_at=? WHERE watch_id=?",
                    (stamp, stamp, w["watch_id"]),
                )
                continue
            price = round(float(price), 2)
            c.execute(
                "INSERT INTO fare_price (watch_id, person, scope, price, currency, source_host, detail,"
                " observed_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    w["watch_id"],
                    person,
                    scope,
                    price,
                    w["currency"],
                    str(res.get("host") or "")[:100] or None,
                    json.dumps({"browser": str(res.get("browser") or "")[:40]}),
                    stamp,
                ),
            )
            alert = TM.fare_alert(price, w["last_price"], w["target_price"], w["drop_pct"])
            c.execute(
                "UPDATE fare_watch SET last_price=?, last_checked_at=?, updated_at=? WHERE watch_id=?",
                (price, stamp, stamp, w["watch_id"]),
            )
            if alert:
                what = _watch_label(w)
                if alert == "drop":
                    pct = round((w["last_price"] - price) / w["last_price"] * 100)
                    words = f"down {pct}% from {w['currency']} {w['last_price']:.0f}"
                else:
                    words = f"under your target of {w['currency']} {w['target_price']:.0f}"
                sigs.append(
                    _signal(
                        w,
                        category="travel:fare",
                        ref=f"fare_watch:{w['watch_id']}",
                        title=f"Fare {what} is {w['currency']} {price:.0f}, {words}."
                        " I never book; it is your call.",
                        urgency="today",
                        key=f"travel:fare:{w['watch_id']}:{stamp[:10]}:{price:.0f}",
                    )
                )
                proposals.append(
                    (
                        w,
                        f"Decide on the {what} fare ({w['currency']} {price:.0f})",
                        f"fare:{w['watch_id']}:{stamp[:10]}",
                    )
                )
    for w, title, ref in proposals:
        _propose(db, w["person"], w["scope"], title, ref, None, None, "Book it yourself if it suits you")
    return _signals_out(co, sigs)


def _watch_label(w) -> str:
    out = f"{w['origin']} to {w['destination']} {w['depart_from']}"
    if w["return_from"]:
        out += f" to {w['return_from']}"
    return out


def intake_calendar(co, spec: dict, body: dict) -> None:
    db = co.db
    person, scope = spec["person"], spec["scope"]
    try:
        tid = int((spec.get("args") or {}).get("trip_id"))
    except (TypeError, ValueError):
        return
    effects = [e for e in body.get("effects") or [] if isinstance(e, dict)]
    done = [e for e in effects if e.get("state") == "done"]
    stamp = _now_s(_clock(db))
    with db.tx() as c:
        rows = _db.rows(
            c, "SELECT * FROM trip WHERE trip_id=? AND person=? AND scope=?", (tid, person, scope)
        )
        if not rows:
            return
        t = rows[0]
        ref = "harbor:" + ",".join(str(e.get("external_id") or "") for e in done)[:300] if done else None
        c.execute("UPDATE trip SET calendar_ref=?, updated_at=? WHERE trip_id=?", (ref, stamp, tid))
    if done and len(done) == len(effects):
        text = f"Added to your calendar: {t['title']} ({len(done)} flight{'s' * (len(done) != 1)})."
    else:
        why = (
            body.get("skipped")
            or next((e.get("error") for e in effects if e.get("error")), "")
            or "nothing added"
        )
        text = f"Could not add {t['title']} to your calendar: {str(why)[:120]}."
    _post(co, person, scope, text, OUT_LINE)


# ---- signals, summary -------------------------------------------------------------------------------


def attention_signals(co, now) -> list:
    """Check-in nudges (the producer runs every minute; each segment once per departure time)."""
    db = co.db
    out = []
    marks = []
    for person, scope, _uid in _owners(co):
        rows = db.query(
            "SELECT s.*, t.caller, t.owner FROM trip_segment s JOIN trip t ON t.trip_id = s.trip_id"
            " WHERE s.person=? AND s.scope=? AND s.kind='flight' AND s.checkin_nudged_at IS NULL"
            " AND s.status IN ('scheduled','changed','delayed') AND t.status != 'cancelled'",
            (person, scope),
        )
        for r in rows:
            dep, opens = _p(r["depart_at"]), _p(r["checkin_opens_at"])
            if dep is None or opens is None or not (opens <= now < dep):
                continue
            when = _local_str(r["depart_at"], r["depart_tz"])
            city = _city(r["origin"])
            out.append(
                _signal(
                    r,
                    category="travel:checkin",
                    ref=f"segment:{r['segment_id']}",
                    title=f"Check-in is open for {_seg_label(r)} {r['origin']} to {r['destination']},"
                    f" departs {when} ({city} time).",
                    urgency="now",
                    due_at=_now_s(dep),
                    key=f"travel:checkin:{r['segment_id']}:{r['depart_at']}",
                )
            )
            marks.append(r)
    stamp = _now_s(now)
    for r in marks:
        with db.tx() as c:
            c.execute(
                "UPDATE trip_segment SET checkin_nudged_at=? WHERE segment_id=?"
                " AND checkin_nudged_at IS NULL",
                (stamp, r["segment_id"]),
            )
        _propose(
            db,
            r["person"],
            r["scope"],
            f"Check in for {_seg_label(r)} {r['origin']} to {r['destination']}",
            f"checkin:{r['segment_id']}",
            _now_s(_p(r["depart_at"])),
            r["depart_tz"],
            "Check in on the airline's site or app",
        )
    return out


def _propose(db, person, scope, title, ref, due_at, due_tz, next_step) -> None:
    """A proposed action for the Family Action Tracker (S4), idempotent on `ref`. A refusal (switch
    off, bad call) is logged by its reason only; it never costs the travel step."""
    try:
        from agent_harbor import action_tracker as A

        with db.tx() as c:
            r = A.create(
                c,
                person,
                scope,
                title=title[:200],
                requester=person,
                item_owner=person,
                origin="travel",
                origin_ref=ref,
                due_at=due_at,
                due_tz=due_tz,
                next_step=next_step,
                source_refs=(ref,),
                created_by=ACTOR,
            )
        if not r.ok:
            why = (r.data or {}).get("reason") or "refused"
            log.info("travel: action tracker proposal not made (%s)", why)
    except Exception as e:  # noqa: BLE001 - a tracker problem never costs the travel step
        log.info("travel: action tracker proposal skipped (%s)", type(e).__name__)


def summary_items(c, person: str, scope: str, kind: str, now, tz: str) -> list[dict]:
    """The "Travel" section: flights and reservations in the next 3 days (today) or 8 days (week),
    trips under way. No codes. DB only."""
    if kind not in ("today", "week"):
        return []
    horizon = now + timedelta(days=3 if kind == "today" else 8)
    out: list[dict] = []
    for s in _db.rows(
        c,
        "SELECT s.*, t.title AS trip_title FROM trip_segment s LEFT JOIN trip t ON t.trip_id = s.trip_id"
        " WHERE s.person=? AND s.scope=? AND s.kind='flight' ORDER BY s.depart_at",
        (person, scope),
    ):
        dep = _p(s["depart_at"])
        if dep is None or not (now - timedelta(hours=2) <= dep <= horizon):
            continue
        line = (
            f"{_local_str(s['depart_at'], s['depart_tz'])} {_city(s['origin']) or s['origin']} time:"
            f" {_seg_label(s)} {s['origin']} to {s['destination']}"
        )
        if s["arrive_at"]:
            line += f", arrives {_local_str(s['arrive_at'], s['arrive_tz'], '%H:%M')} local"
        detail = _j(s["status_detail"], {})
        if s["status"] == "cancelled":
            line += " (CANCELLED)"
        elif s["status"] == "delayed":
            line += (
                f" (delayed{' ' + str(detail.get('delay_min')) + ' min' if detail.get('delay_min') else ''})"
            )
        elif s["status"] == "changed":
            line += " (changed)"
        if detail.get("gate"):
            line += f", gate {detail['gate']}"
        opens = _p(s["checkin_opens_at"])
        if s["status"] != "cancelled" and opens and opens > now:
            line += f"; check-in opens {_local_str(s['checkin_opens_at'], tz)}"
        out.append({"ref": f"travel:segment:{s['segment_id']}", "section": "travel", "text": line})
    for r in _db.rows(
        c,
        "SELECT * FROM reservation WHERE person=? AND scope=? AND status != 'cancelled' ORDER BY start_at",
        (person, scope),
    ):
        st = _p(r["start_at"])
        if st is None or not (now - timedelta(hours=2) <= st <= horizon):
            continue
        what = {"hotel": "Hotel", "car": "Car", "restaurant": "Table", "activity": "Activity"}.get(
            r["kind"], "Booking"
        )
        line = f"{_local_str(r['start_at'], r['tz'])}: {what} at {r['name'][:80]}"
        if r["party_size"]:
            line += f", party of {r['party_size']}"
        if r["cancellation_terms"]:
            line += f" (cancellation: {r['cancellation_terms'][:80]})"
        out.append({"ref": f"travel:reservation:{r['reservation_id']}", "section": "travel", "text": line})
    for t in _db.rows(
        c,
        "SELECT * FROM trip WHERE person=? AND scope=? AND status='active' ORDER BY start_at",
        (person, scope),
    ):
        out.append(
            {"ref": f"travel:trip:{t['trip_id']}", "section": "travel", "text": f"On a trip: {t['title']}"}
        )
    return out[:10]


# ---- the travel tick: states, steps, cards ----------------------------------------------------------


def tick(co, now) -> None:
    for person, scope, uid in _owners(co):
        try:
            _tick_one(co, person, scope, uid, now)
        except Exception:  # noqa: BLE001
            log.exception("travel tick failed for %s", scope)


def _tick_one(co, person, scope, uid, now: datetime) -> None:
    db = co.db
    stamp = _now_s(now)
    tz = _tz(db, person, scope, co.cfg)
    with db.tx() as c:
        for t in _db.rows(
            c,
            "SELECT trip_id FROM trip WHERE person=? AND scope=? AND status IN ('planned','active')",
            (person, scope),
        ):
            refresh_trip(c, int(t["trip_id"]), now, stamp)
        today = now.astimezone(ZoneInfo(tz)).date()
        for w in _db.rows(
            c, "SELECT * FROM fare_watch WHERE person=? AND scope=? AND status='active'", (person, scope)
        ):
            if TM.fare_expired(dict(w), today):
                c.execute(
                    "UPDATE fare_watch SET status='expired', updated_at=? WHERE watch_id=?",
                    (stamp, w["watch_id"]),
                )
        # travel.checkin_hours changed since intake: future, not yet nudged openings follow it
        hours = checkin_hours(c, person, scope)
        for sg in _db.rows(
            c,
            "SELECT segment_id, depart_at, checkin_opens_at FROM trip_segment WHERE person=? AND scope=?"
            " AND checkin_nudged_at IS NULL AND status NOT IN ('cancelled','departed','arrived')",
            (person, scope),
        ):
            dep = _p(sg["depart_at"])
            if dep is not None and dep > now:
                want = _now_s(TX.checkin_opens(dep, hours))
                if want != sg["checkin_opens_at"]:
                    c.execute(
                        "UPDATE trip_segment SET checkin_opens_at=? WHERE segment_id=?",
                        (want, sg["segment_id"]),
                    )
        due_status = bool(_due_segments(c, person, scope, now))
        due_fares = bool(_due_watches(c, person, scope, now))
    if due_status and not _open(db, person, scope, "status"):
        enqueue(db, co.cfg, person, scope, "status")
    if due_fares and not _open(db, person, scope, "fare"):
        enqueue(db, co.cfg, person, scope, "fare")
    if card_due(now, tz, db, person, scope):
        _post_cards(co, person, scope, uid, now)
        _post_backfill_summary(co, person, scope, now)


def card_due(now: datetime, tz: str, db=None, person=None, scope=None) -> bool:
    """Handoff section 17: cards and the travel summary at or after 07:40 local, never in quiet hours."""
    from agent_harbor.awareness import attention as AT

    loc = now.astimezone(ZoneInfo(tz))
    if loc.strftime("%H:%M") < CARD_AT:
        return False
    if db is not None:
        return not AT.quiet_now(db, person, scope, now, tz)
    return not AT.in_quiet(now, tz, AT.parse_quiet(AT.QUIET_DEFAULT))


def _post(co, person, scope, text: str, kind: str, markup: dict | None = None) -> int | None:
    from agent_harbor.agents import pilot_says
    from agent_harbor.awareness import attention as AT
    from agent_harbor.engine.email_path import MINI

    db = co.db
    chat = AT.chat_for(db, person, co.cfg)
    if chat is None:
        return None
    conv = db.conversation_for(chat, None, None, "General", MINI)
    return db.enqueue_outbound(
        chat, None, pilot_says(text), int(conv["conversation_id"]), None, kind, reply_markup=markup
    )


def in_calendar(db, person, scope, trip) -> bool:
    """Is the trip in his calendar? The calendar watch's current snapshot (14 days) and calendar
    periods: a flight event near a departure, an event naming a flight number, or a travel period
    over the trip."""
    from agent_harbor.awareness import calendar as CAL

    segs = db.query(
        "SELECT * FROM trip_segment WHERE trip_id=? AND status != 'cancelled'", (trip["trip_id"],)
    )
    a, b = _p(trip["start_at"]), _p(trip["end_at"])
    try:
        for p in db.query(
            'SELECT start, "end" AS end_at FROM calendar_period WHERE person=? AND scope=?'
            " AND status='active'"
            " AND kind IN ('travel','vacation')",
            (person, scope),
        ):
            ps, pe = _p(p["start"]), _p(p["end_at"]) or _p(p["start"])
            if a and ps and pe and ps - timedelta(days=1) <= a <= pe + timedelta(days=1):
                return True
    except Exception:  # noqa: BLE001 - columns differ: the snapshot check below still answers
        pass
    for cur in db.query(
        "SELECT snapshot_path FROM watch_cursor WHERE scope=? AND source='calendar'",
        (scope,),
    ):
        snap = CAL._read_snapshot(cur["snapshot_path"]) or {}
        events = snap.get("events") if isinstance(snap.get("events"), list) else []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            title = str(ev.get("title") or "")
            st = CAL.parse_dt(ev.get("start"))
            for s in segs:
                dep = _p(s["depart_at"])
                if TX._in_text(f"{s['carrier']}{s['number']}", title):
                    return True
                if st and dep and abs(st - dep) <= timedelta(hours=3) and CAL.is_flight(ev):
                    return True
    return False if (a and b) else True


def card_hash(db, trip) -> str:
    segs = db.query(
        "SELECT external_key, depart_at FROM trip_segment WHERE trip_id=? AND status != 'cancelled'"
        " ORDER BY segment_id",
        (trip["trip_id"],),
    )
    raw = json.dumps([trip["trip_id"], trip["person"], trip["scope"], [list(s) for s in segs]])
    return hashlib.sha256(raw.encode()).hexdigest()


def callback(code: str, trip_id: int, h: str) -> str:
    return f"{CB}{code}:{int(trip_id)}:{h[:12]}"


_CB_RE = re.compile(r"tv:(a|n):([0-9]{1,9}):([0-9a-f]{12})")


def parse_callback(data: str | None) -> tuple[str, int, str] | None:
    m = _CB_RE.fullmatch(data or "")
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def is_callback(data: str | None) -> bool:
    return bool(data) and str(data).startswith(CB)


def _post_cards(co, person, scope, uid, now: datetime) -> int:
    db = co.db
    lo, hi = _now_s(now), _now_s(now + timedelta(days=CALENDAR_LOOKAHEAD_DAYS))
    n = 0
    for t in db.query(
        "SELECT * FROM trip WHERE person=? AND scope=? AND status='planned' AND calendar_ref IS NULL"
        " AND calendar_proposed_at IS NULL AND start_at >= ? AND start_at <= ? ORDER BY start_at",
        (person, scope, lo, hi),
    ):
        if n >= MAX_CARDS_PER_TICK:
            break
        segs = db.query(
            "SELECT * FROM trip_segment WHERE trip_id=? AND status != 'cancelled' ORDER BY depart_at",
            (t["trip_id"],),
        )
        if not segs:
            continue
        stamp = _now_s(now)
        if in_calendar(db, person, scope, t):
            with db.tx() as c:
                c.execute(
                    "UPDATE trip SET calendar_ref='found', updated_at=? WHERE trip_id=?",
                    (stamp, t["trip_id"]),
                )
            continue
        lines = [f"Your trip {t['title']} is not in your calendar. Add the flights?"]
        for s in segs[:6]:
            lines.append(
                f"- {_seg_label(s)} {s['origin']} to {s['destination']},"
                f" {_local_str(s['depart_at'], s['depart_tz'])} {_city(s['origin']) or s['origin']} time"
            )
        h = card_hash(db, t)
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Add to calendar", "callback_data": callback("a", t["trip_id"], h)},
                    {"text": "No thanks", "callback_data": callback("n", t["trip_id"], h)},
                ]
            ]
        }
        if _post(co, person, scope, "\n".join(lines), OUT_CARD, markup) is None:
            continue
        with db.tx() as c:
            c.execute(
                "UPDATE trip SET calendar_proposed_at=?, updated_at=? WHERE trip_id=?",
                (stamp, stamp, t["trip_id"]),
            )
        db.audit("coordinator", "travel.calendar_card", "posted", entity=f"trip:{t['trip_id']}")
        _propose(
            db,
            person,
            scope,
            f"Add {t['title']} to the calendar",
            f"calendar:{t['trip_id']}",
            t["start_at"],
            t["tz"],
            "Tap Add to calendar on the card",
        )
        n += 1
    return n


def tap(db, cfg, user_id, chat_id, chat_type, data: str | None) -> tuple[str, bool]:
    """[Add to calendar] / [No thanks]: only an answerer of the trip's scope, in a private chat,
    with the card's hash (the trip unchanged since the card); once."""
    from agent_harbor import ask

    actor = f"telegram:{user_id}"
    parsed = parse_callback(data)
    if parsed is None:
        return "Unknown button.", False
    code, tid, h12 = parsed
    rows = db.query("SELECT * FROM trip WHERE trip_id=?", (tid,))
    if not rows:
        return "This button does not match a trip; nothing done.", False
    t = rows[0]
    if user_id not in ask.answerers(cfg, t["scope"]) or chat_type != "private" or chat_id != user_id:
        db.audit(
            actor, "travel.tap", "rejected", entity=f"trip:{tid}", metadata={"reason": "user not allowed"}
        )
        return "Not allowed.", False
    if not card_hash(db, t).startswith(h12):
        db.audit(actor, "travel.tap", "rejected", entity=f"trip:{tid}", metadata={"reason": "hash"})
        return "This trip changed since the card; nothing done.", False
    if t["calendar_ref"] is not None:
        return "Already answered.", False
    stamp = db.now()
    if code == "n":
        with db.tx() as c:
            c.execute("UPDATE trip SET calendar_ref='declined', updated_at=? WHERE trip_id=?", (stamp, tid))
        db.audit(actor, "travel.tap", "declined", entity=f"trip:{tid}")
        return "OK, not added.", True
    if not _switch_on():
        return "Travel is switched off; nothing done.", False
    with db.tx() as c:
        c.execute("UPDATE trip SET calendar_ref='requested', updated_at=? WHERE trip_id=?", (stamp, tid))
    task = enqueue(db, cfg, t["person"], t["scope"], "calendar_add", trip_id=tid)
    db.audit(actor, "travel.tap", "approved", entity=f"trip:{tid}", metadata={"task": task})
    return "Adding it to your calendar.", True


def _post_backfill_summary(co, person, scope, now: datetime) -> None:
    db = co.db
    ent = f"person:{person}"
    if db.one("SELECT 1 FROM audit_event WHERE operation=? AND entity=? LIMIT 1", (MARK_SUMMARY, ent)):
        return
    with db.tx() as c:
        if not backfill_done(c, person, scope):
            return
    trips = db.query(
        "SELECT * FROM trip WHERE person=? AND scope=? AND status IN ('planned','active') ORDER BY start_at",
        (person, scope),
    )
    ress = db.one(
        "SELECT COUNT(*) FROM reservation WHERE person=? AND scope=? AND status != 'cancelled'"
        " AND start_at >= ?",
        (person, scope, _now_s(now)),
    )[0]
    lines = [
        f"Travel: from 12 months of mail I found {len(trips)} upcoming trip(s) and {ress}"
        " upcoming reservation(s)."
    ]
    lines += [f"- {t['title']}" for t in trips[:8]]
    if trips:
        lines.append("I will nudge you when check-in opens. /travel is not a command; ask me about a trip.")
    if _post(co, person, scope, "\n".join(lines), OUT_LINE) is not None:
        db.audit(
            "coordinator",
            MARK_SUMMARY,
            "posted",
            entity=ent,
            metadata={"trips": len(trips), "reservations": ress},
        )


# ---- engine ops -------------------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TripListArgs(_Args):
    when: Literal["upcoming", "past", "all"] = "upcoming"


class IdArgs(_Args):
    id: int = Field(ge=1, description="The trip or watch number (from the list).")


class FareWatchListArgs(_Args):
    status: Literal["active", "all"] = "active"


_IATA = r"^[A-Za-z]{3}$"


class FareWatchCreateArgs(_Args):
    origin: str = Field(pattern=_IATA, description="Departure airport (IATA), e.g. DEN.")
    destination: str = Field(pattern=_IATA, description="Arrival airport (IATA), e.g. MEX.")
    depart_from: date = Field(description="Outbound date (or the first outbound date of a range).")
    depart_to: date | None = Field(default=None, description="Last outbound date of a range.")
    return_from: date | None = Field(default=None, description="Return date (round trip).")
    return_to: date | None = None
    target_price: float | None = Field(default=None, gt=0, lt=100000, description="Alert under this price.")
    currency: str = Field(default="USD", pattern=r"^[A-Za-z]{3}$")
    drop_pct: float = Field(default=10, ge=1, le=90, description="Alert on a drop of this % or more.")


ARGS: dict = {
    "trip_list": TripListArgs,
    "trip_show": IdArgs,
    "fare_watch_list": FareWatchListArgs,
    "fare_watch_create": FareWatchCreateArgs,
    "fare_watch_cancel": IdArgs,
}


def _refused(text: str):
    from agent_harbor.engine.act import Refused

    return Refused(text)


def _person(db, scope: str) -> str | None:
    from agent_harbor import profile as PF

    with db.tx() as c:
        return PF.person_of_scope(c, scope)


def engine_op(desk, ctx, op: str, a):
    db = desk.db
    person = _person(db, ctx.scope)
    if person is None:
        raise _refused(f"no person for scope {ctx.scope}")
    if op == "trip_list":
        return trip_list(db, person, ctx.scope, a.when)
    if op == "trip_show":
        return trip_show(db, person, ctx.scope, a.id)
    if op == "fare_watch_list":
        return fare_watch_list(db, person, ctx.scope, a.status)
    if op == "fare_watch_create":
        return _plan_watch_create(desk, ctx, person, a)
    if op == "fare_watch_cancel":
        return _plan_watch_cancel(desk, ctx, person, a)
    raise _refused(f"{op} is not a travel operation")


def trip_list(db, person, scope, when: str = "upcoming") -> tuple[str, dict]:
    now = _now_s(_clock(db))
    sql = "SELECT * FROM trip WHERE person=? AND scope=?"
    if when == "upcoming":
        sql += " AND status IN ('planned','active') AND (end_at IS NULL OR end_at >= ?)"
        args = (person, scope, now)
    elif when == "past":
        sql += " AND (status IN ('done','cancelled') OR end_at < ?)"
        args = (person, scope, now)
    else:
        args = (person, scope)
    rows = db.query(sql + " ORDER BY start_at LIMIT 30", args)
    if not rows:
        return "No trips found.", {"trips": []}
    lines, data = [], []
    for t in rows:
        n = db.one(
            "SELECT COUNT(*) FROM trip_segment WHERE trip_id=? AND status != 'cancelled'", (t["trip_id"],)
        )[0]
        m = db.one(
            "SELECT COUNT(*) FROM reservation WHERE trip_id=? AND status != 'cancelled'", (t["trip_id"],)
        )[0]
        lines.append(f"{t['trip_id']}. {t['title']} [{t['status']}] {n} flight(s), {m} reservation(s)")
        data.append(
            {"id": t["trip_id"], "title": t["title"], "status": t["status"], "start_at": t["start_at"]}
        )
    return "\n".join(lines), {"trips": data}


def trip_show(db, person, scope, tid: int) -> tuple[str, dict]:
    rows = db.query("SELECT * FROM trip WHERE trip_id=? AND person=? AND scope=?", (tid, person, scope))
    if not rows:
        raise _refused(f"no trip {tid}")
    t = rows[0]
    lines = [f"Trip {tid}: {t['title']} [{t['status']}]"]
    for s in db.query("SELECT * FROM trip_segment WHERE trip_id=? ORDER BY depart_at", (tid,)):
        ln = (
            f"- {_seg_label(s)} {s['origin']} {_local_str(s['depart_at'], s['depart_tz'])}"
            f" to {s['destination']}"
            + (f" {_local_str(s['arrive_at'], s['arrive_tz'])}" if s["arrive_at"] else "")
            + f" [{s['status']}]"
        )
        pax = _j(s["passengers"], [])
        if pax:
            ln += f", passengers: {', '.join(pax[:6])}"
        if s["confirmation_code"]:
            ln += f", confirmation {TX.mask(s['confirmation_code'])}"
        if s["checkin_opens_at"] and s["status"] != "cancelled":
            opens = _local_str(s["checkin_opens_at"], s["depart_tz"])
            ln += f", check-in opens {opens} ({_city(s['origin'])} time)"
        lines.append(ln)
    for r in db.query("SELECT * FROM reservation WHERE trip_id=? ORDER BY start_at", (tid,)):
        ln = f"- {r['kind']}: {r['name']} {_local_str(r['start_at'], r['tz'])} [{r['status']}]"
        if r["party_size"]:
            ln += f", party of {r['party_size']}"
        if r["cancellation_terms"]:
            ln += f", cancellation: {r['cancellation_terms'][:120]}"
        if r["confirmation_code"]:
            ln += f", confirmation {TX.mask(r['confirmation_code'])}"
        lines.append(ln)
    return "\n".join(lines), {"trip": {"id": tid, "title": t["title"], "status": t["status"]}}


def fare_watch_list(db, person, scope, status: str = "active") -> tuple[str, dict]:
    sql = "SELECT * FROM fare_watch WHERE person=? AND scope=?"
    rows = db.query(
        sql + (" AND status='active'" if status == "active" else "") + " ORDER BY watch_id", (person, scope)
    )
    if not rows:
        return "No fare watches.", {"watches": []}
    lines = []
    for w in rows:
        ln = f"{w['watch_id']}. {_watch_label(w)} [{w['status']}]"
        if w["target_price"]:
            ln += f", alert under {w['currency']} {w['target_price']:.0f}"
        ln += f" or a {w['drop_pct']:.0f}% drop"
        if w["last_price"]:
            ln += f"; last seen {w['currency']} {w['last_price']:.0f}"
        lines.append(ln)
    return "\n".join(lines), {"watches": [{"id": w["watch_id"], "status": w["status"]} for w in rows]}


def _plan_watch_create(desk, ctx, person: str, a: FareWatchCreateArgs) -> dict:
    if not _switch_on():
        raise _refused("travel is switched off")
    db = desk.db
    today = _clock(db).date()
    if a.depart_from < today:
        raise _refused("the outbound date is in the past")
    if a.depart_to and a.depart_to < a.depart_from:
        raise _refused("depart_to is before depart_from")
    if a.return_from and a.return_from < a.depart_from:
        raise _refused("the return is before the outbound")
    o, d, cur = a.origin.upper(), a.destination.upper(), a.currency.upper()
    if o == d:
        raise _refused("origin and destination are the same")
    dup = db.one(
        "SELECT watch_id FROM fare_watch WHERE person=? AND scope=? AND status='active' AND origin=? AND"
        " destination=? AND depart_from=? AND COALESCE(return_from,'')=?",
        (
            person,
            ctx.scope,
            o,
            d,
            a.depart_from.isoformat(),
            a.return_from.isoformat() if a.return_from else "",
        ),
    )
    if dup is not None:
        raise _refused(f"fare watch {dup[0]} already watches that")
    payload = {
        "origin": o,
        "destination": d,
        "depart_from": a.depart_from.isoformat(),
        "depart_to": a.depart_to.isoformat() if a.depart_to else None,
        "return_from": a.return_from.isoformat() if a.return_from else None,
        "return_to": a.return_to.isoformat() if a.return_to else None,
        "target_price": a.target_price,
        "currency": cur,
        "drop_pct": a.drop_pct,
    }

    def run():
        now = db.now()
        with db.tx() as c:
            cur_ = c.execute(
                "INSERT INTO fare_watch (caller, scope, owner, person, origin, destination, depart_from,"
                " depart_to, return_from, return_to, currency, target_price, drop_pct, created_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ctx.caller,
                    ctx.scope,
                    ctx.owner,
                    person,
                    o,
                    d,
                    payload["depart_from"],
                    payload["depart_to"],
                    payload["return_from"],
                    payload["return_to"],
                    cur,
                    a.target_price,
                    a.drop_pct,
                    ctx.actor,
                    now,
                    now,
                ),
            )
            wid = int(cur_.lastrowid)
        tgt = f", alert under {cur} {a.target_price:.0f}" if a.target_price else ""
        text = (
            f"Watching fares {o} to {d} {payload['depart_from']}"
            + (f" to {payload['return_from']}" if payload["return_from"] else "")
            + f"{tgt} or on a {a.drop_pct:.0f}% drop; checked once a day. I never book or pay."
        )
        return text, {"watch_id": wid}, {"op": "fare_watch_cancel", "args": {"id": wid}}, f"fare_watch:{wid}"

    return {"payload": payload, "decision": "tell", "run": run}


def _plan_watch_cancel(desk, ctx, person: str, a: IdArgs) -> dict:
    db = desk.db
    w = db.one(
        "SELECT * FROM fare_watch WHERE watch_id=? AND person=? AND scope=?", (a.id, person, ctx.scope)
    )
    if w is None:
        raise _refused(f"no fare watch {a.id}")
    if w["status"] != "active":
        raise _refused(f"fare watch {a.id} is already {w['status']}")

    def run():
        with db.tx() as c:
            c.execute(
                "UPDATE fare_watch SET status='cancelled', updated_at=? WHERE watch_id=?", (db.now(), a.id)
            )
        return (
            f"Stopped fare watch {a.id} ({_watch_label(w)}).",
            {"watch_id": a.id},
            None,
            f"fare_watch:{a.id}",
        )

    return {"payload": {"watch_id": a.id, "status": "cancelled"}, "decision": "tell", "run": run}
