"""Coordinator side of the text messages watcher (the design notes, 3.5, 4.6;
contract by N0 0099, filled by M1 0106). The reader is connectors/messages_store.py and the probe
step is worker/engine_messages.py: chat.db is opened only there, inside the worker LaunchAgent.
CLAUDE.md Rule 1: nothing here opens chat.db, starts a process or runs a model.

The watcher is one engine job per scope: kind `watch`, config {"source": "messages",
"awareness": true}, `next_run_at` NULL (the engine scheduler never fires it). It is made once by

    ~/agent-harbor/venv/bin/python -m agent_harbor.messages_watch create-job [--scope personal:owner]
    ~/agent-harbor/venv/bin/python -m agent_harbor.messages_watch status

Contract:

    probe_tick(co, now) -> list[int]
        awareness/hooks.py `messages_probe` (every 180 s, switch `messages_watch`): insert the
        job_run of the current 3-minute slot and ENQUEUE one engine task (capability
        engine_email, the mini worker). Never two at once (an open run skips the slot).
    lease(c, et, job, now) -> dict           (engine/email_path._watch_lease dispatch)
        the worker's lease (mode "messages"): person, scope, cursor, the last 26 h of seen
        guids (rescan dedupe), muted chats, whether the daily account check is due, budget and
        the triage_text model for M2, plus M2's own `messages.lease_extra` when it exists.
        Closed when the job is not active, the switch is off or access.messages.read is off.
    record(co, et, ok, rep, error)           (engine/email_path.on_complete dispatch)
        seen_item rows (source 'messages:local', external_id 'msg:<guid>'; no text, design
        3.5), text_handle and text_chat upkeep, the cursor (watch_cursor.mail_rowid = chat.db
        ROWID, store_file_id = device:inode), incidents for a failed self-check, then M2's
        `messages.record_triage(co, job, person, scope, rep)` when it exists. The first good run
        is a silent baseline: cursor only, no seen rows, no signals.

Preview kinds owned here (worker side): `messages_schema` (PRAGMA table_info only, no rows; a
pass opens the reader's gate) and `messages_scan` (counts only, cursor untouched).
engine-connectors.json `messages_read: false` is a hard off (worker side).

Reuse of watch_cursor columns for the daily account check (4.6): `page_fetched_at` = when it last
ran, `page_hash` = "account:<state>" (ok / signed_out / needs helper 1.6 / unavailable).
`send_blocked()` reads it.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import sys
from datetime import UTC, datetime, timedelta

log = logging.getLogger("agent_harbor.messages_watch")

PREVIEW_KINDS: frozenset[str] = frozenset({"messages_schema", "messages_scan"})
SWITCH = "messages_watch"
CONNECTOR_KEY = "messages_read"
PROBE_EVERY_S = 180
SOURCE = "messages"
SEEN_SOURCE = "messages:local"  # one chat.db per Mac: the store, not an account
TITLE = "Text messages watcher"
SCHEDULE_TEXT = "every 3m"  # display only; the hook decides (jobs.MIN_INTERVAL_S floor 3 min)
SEEN_WINDOW_H = 26  # rescan dedupe covers the 24 h rescan window plus slack
SEEN_IN_LEASE = 2000
ACCOUNT_CHECK_S = 24 * 3600
INCIDENT_SERVICE = "harbor_messages"
OPEN_TASK_STATES = ("queued", "assigned", "running", "reconciling", "waiting_for_approval", "blocked")
INCIDENT_TITLES = {
    "format_changed": "Messages database format changed",
    "self_check": "Text messages watcher self-check failed",
    "signed_out": "Messages on the mini is not signed in as you",
}


# ---- jobs ------------------------------------------------------------------------------------------


def _cfg(job) -> dict:
    try:
        cfg = json.loads(job["config"] or "{}")
    except (TypeError, ValueError, KeyError, IndexError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def is_messages_job(job) -> bool:
    if job is None:
        return False
    return _cfg(job).get("source") == SOURCE and _cfg(job).get("awareness") is True


def jobs(db) -> list:
    return [
        r
        for r in db.query("SELECT * FROM job WHERE status IN ('active','paused','failing') ORDER BY job_id")
        if is_messages_job(r)
    ]


def create_job(db, *, caller: str, scope: str, owner: str, tz: str, creator: str = "owner") -> int | None:
    """The watcher job of a scope (idempotent: None when it exists). next_run_at stays NULL."""
    from agent_harbor.engine.store import EngineStore, JobSpec

    if any(r["scope"] == scope for r in jobs(db)):
        return None
    spec = JobSpec(
        caller=caller,
        scope=scope,
        owner=owner,
        creator=creator,
        kind="watch",
        title=TITLE,
        schedule=SCHEDULE_TEXT,
        tz=tz,
        config={"source": SOURCE, "awareness": True},
        catch_up="skip",
    )
    jid = EngineStore(db).create_job(spec)
    with db.tx() as c:  # the engine scheduler never fires it: the awareness hook does
        c.execute("UPDATE job SET next_slot=NULL, next_run_at=NULL WHERE job_id=?", (jid,))
    return jid


def _person(c, job) -> str:
    from agent_harbor import profile as PF

    return PF.person_of_scope(c, job["scope"]) or job["owner"]


def slot_for(now: datetime) -> datetime:
    n = now.astimezone(UTC)
    return n.replace(minute=(n.minute // 3) * 3, second=0, microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def fire(co, job, now: datetime) -> int | None:
    """Enqueue the probe step for the current slot. None: slot done, or the previous run is open."""
    from agent_harbor.awareness.calendar import _conversation
    from agent_harbor.engine import jobs as J
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI
    from agent_harbor.engine.store import EngineStore

    if job["status"] not in J.FIRES:  # task 0127: 'failing' = stopped
        return None
    db = co.db
    busy = db.one(
        "SELECT e.task_id FROM engine_task e JOIN task t ON t.task_id = e.task_id"
        f" WHERE e.job_id=? AND e.mode='watch' AND t.status IN ({','.join('?' * len(OPEN_TASK_STATES))})",
        (job["job_id"], *OPEN_TASK_STATES),
    )
    if busy is not None:
        return None
    store = EngineStore(db)
    slot = slot_for(now)
    with db.tx() as c:
        run_id = store.insert_run(job, slot, "dispatched", False)
        if run_id is None:
            return None
        spec = {"engine": "watch", "job_id": job["job_id"], "run_id": run_id}
        tid = db.create_task(_conversation(co), json.dumps(spec, sort_keys=True), MINI, kind="chat")
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
        c.execute(
            "INSERT INTO engine_task (task_id, caller, scope, owner, mode, job_id, run_id, created_at)"
            " VALUES (?,?,?,?, 'watch', ?, ?, ?)",
            (tid, job["caller"], job["scope"], job["owner"], job["job_id"], run_id, db.now()),
        )
        c.execute("UPDATE job_run SET task_id=? WHERE run_id=?", (tid, run_id))
        c.execute(
            "UPDATE job SET last_slot=?, last_run_at=?, updated_at=? WHERE job_id=?",
            (_iso(slot), db.now(), db.now(), job["job_id"]),
        )
    return tid


def probe_tick(co, now) -> list[int]:
    """Hook `messages_probe` (every 180 s, switch `messages_watch`). Returns the task ids queued."""
    out = []
    for job in jobs(co.db):
        try:
            tid = fire(co, job, now)
        except Exception:  # noqa: BLE001 - one bad job must not stop the others
            log.exception("messages: job %s could not be fired", job["job_id"])
            continue
        if tid is not None:
            out.append(tid)
    return out


# ---- lease (inside Database.lease_next's transaction) ---------------------------------------------


def _setting(c, person: str, scope: str, key: str):
    from agent_harbor.awareness import settings as S
    from agent_harbor.awareness import settings_registry as REG

    try:
        return S.effective(c, person, scope, key)
    except Exception:  # noqa: BLE001 - an older schema / bad row: the registry default
        return REG.default(key)


def read_on(c, person: str, scope: str) -> bool:
    return _setting(c, person, scope, "access.messages.read") != "off"


def _m2(name: str):
    try:
        fn = getattr(importlib.import_module("agent_harbor.messages"), name, None)
    except ImportError:
        return None
    return fn if callable(fn) else None


def _cursor_of(c, job_id: int) -> dict | None:
    cur = c.execute("SELECT mail_rowid, store_file_id FROM watch_cursor WHERE job_id=?", (job_id,)).fetchone()
    if cur is None or cur[0] is None:
        return None  # no baseline yet: the next good run takes it
    return {"last_rowid": int(cur[0]), "file_id": cur[1]}


def _seen(c, job_id: int, now: datetime) -> list[str]:
    since = _iso(now - timedelta(hours=SEEN_WINDOW_H))
    return [
        r[0]
        for r in c.execute(
            "SELECT external_id FROM seen_item WHERE job_id=? AND source=? AND first_seen_at >= ?"
            " ORDER BY item_id DESC LIMIT ?",
            (job_id, SEEN_SOURCE, since, SEEN_IN_LEASE),
        )
    ]


def _muted(c, person: str, scope: str) -> list[str]:
    rows = {
        r[0]
        for r in c.execute(
            "SELECT chat_guid FROM text_chat WHERE person=? AND scope=? AND (muted=1 OR spam=1)",
            (person, scope),
        )
    }
    extra = _setting(c, person, scope, "messages.mute") or []
    rows |= {str(x) for x in extra if isinstance(x, str)}
    return sorted(rows)


def _account_due(c, job_id: int, now: datetime) -> bool:
    from agent_harbor.db.repository import parse_iso

    r = c.execute("SELECT page_fetched_at FROM watch_cursor WHERE job_id=?", (job_id,)).fetchone()
    if r is None or not r[0]:
        return True
    try:
        return (now - parse_iso(r[0])).total_seconds() >= ACCOUNT_CHECK_S
    except (TypeError, ValueError):
        return True


def lease(c, et, job, now: datetime | None = None) -> dict:
    from agent_harbor.awareness import switches as SW
    from agent_harbor.awareness.models import lease_model
    from agent_harbor.engine import budget as B

    now = now or datetime.now(UTC)
    closed = {"mode": "closed", "job_id": et["job_id"], "run_id": et["run_id"]}
    if job["status"] not in ("active", "failing"):
        return {**closed, "decision": "job not active"}
    if not SW.enabled(SWITCH):
        return {**closed, "decision": f"switch {SWITCH} off"}
    person = _person(c, job)
    if not read_on(c, person, job["scope"]):
        return {**closed, "decision": "access.messages.read off"}
    cfg = _cfg(job)
    out = {
        "mode": "messages",
        "job_id": job["job_id"],
        "run_id": et["run_id"],
        "person": person,
        "scope": job["scope"],
        "caller": job["caller"],
        "owner": job["owner"],
        "tz": job["tz"],
        "cursor": _cursor_of(c, job["job_id"]),
        "seen": _seen(c, job["job_id"], now),
        "muted": _muted(c, person, job["scope"]),
        "account_check": _account_due(c, job["job_id"], now),
        "budget": B.model_allowed(c, job["owner"], now),
        "model": lease_model(c, "triage_text", person, job["scope"], job=cfg),
    }
    if isinstance(cfg.get("apple_id"), str) and cfg["apple_id"]:
        out["apple_id"] = cfg["apple_id"]
    extra = _m2("lease_extra")  # M2: brief, rules, important contacts, nudge settings
    if extra is not None:
        try:
            out["triage"] = extra(c, job, person, job["scope"], now)
        except Exception:  # noqa: BLE001 - the probe still runs; M2's step sees no extra
            log.exception("messages: lease_extra failed")
    return out


# ---- record (inside EmailPath.on_complete's transaction) ------------------------------------------


def _finish(db, et, ok: bool, error: str | None = None, neutral: bool = False) -> None:
    from agent_harbor.engine.store import EngineStore

    if et["run_id"] is not None:
        EngineStore(db).finish_run(et["run_id"], ok, error, neutral=neutral)


def _quiet(rep: dict) -> bool:
    """Task 0127: an ok probe that did not do its work (a gate, chat.db busy, an M2 wait that keeps
    the same texts for the next run) keeps the failure count. A quiet good run (nothing new) and a
    triage that ran both reset it (review r1)."""
    return bool(rep.get("gate") or rep.get("retry"))


def _incident(co, job, inc: dict) -> None:
    from agent_harbor import incidents

    kind = str(inc.get("kind") or "self_check")
    title = INCIDENT_TITLES.get(kind, INCIDENT_TITLES["self_check"])
    msg = {
        "format_changed": "The watcher stopped reading texts until the reader is fixed and"
        " `preview messages_schema` passes again.",
        "signed_out": "Sending stays blocked until Messages on the mini is signed in with your Apple ID.",
    }.get(kind, "The watcher stopped this run; it tries again in 3 minutes.")
    reason = str(inc.get("reason") or "")[:200]
    incidents.record_event(
        co.db,
        incidents.harbor_event(
            INCIDENT_SERVICE,
            "failing",
            "warning",
            f"Agent Harbor: {title}",
            f"{msg} ({reason})" if reason else msg,
            f"{INCIDENT_SERVICE}:{kind}:{job['job_id']}:{co.db.now()[:10]}",  # one per kind per day
        ),
    )


def _recovered(co) -> None:
    from agent_harbor import incidents

    if incidents.active_incident(co.db, INCIDENT_SERVICE) is None:
        return
    incidents.record_event(
        co.db,
        incidents.harbor_event(
            INCIDENT_SERVICE,
            "recovered",
            "info",
            "Agent Harbor: text messages watcher reads again",
            "The watcher's self-check passed.",
            f"{INCIDENT_SERVICE}:recovered:{co.db.now()}",
        ),
    )


def _cursor_row(c, job, now: str) -> None:
    c.execute(
        "INSERT INTO watch_cursor (job_id, caller, scope, owner, source, updated_at) VALUES (?,?,?,?,?,?)"
        " ON CONFLICT (job_id) DO NOTHING",
        (job["job_id"], job["caller"], job["scope"], job["owner"], SOURCE, now),
    )


def _record_account(db, job, acct: dict) -> None:
    state = str(acct.get("state") or "unavailable")[:20]
    with db.tx() as c:
        _cursor_row(c, job, db.now())
        c.execute(
            "UPDATE watch_cursor SET page_fetched_at=?, page_hash=? WHERE job_id=?",
            (db.now(), f"account:{state}", job["job_id"]),
        )


def send_blocked(c, job_id: int) -> bool:
    """True when the last daily account check said Messages is not signed in as him (M4 checks
    this before a send; design 4.6)."""
    r = c.execute("SELECT page_hash FROM watch_cursor WHERE job_id=?", (job_id,)).fetchone()
    return r is not None and r[0] == "account:signed_out"


def _upkeep(db, job, person: str, texts: list[dict]) -> None:
    """text_handle (handle -> contact cache) and text_chat rows (design 3.4, 6). Names are T3 data."""
    now = db.now()
    scope = job["scope"]
    with db.tx() as c:
        for m in texts:
            h = str(m.get("handle") or "")[:100]
            kind = (
                m.get("sender_kind")
                if m.get("sender_kind") in ("contact", "short_code", "unknown")
                else "unknown"
            )
            if h:
                c.execute(
                    "INSERT INTO text_handle (person, scope, handle, sender_kind, contact_name, contact_ref,"
                    " refreshed_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT (person, scope, handle) DO UPDATE SET"
                    " sender_kind=excluded.sender_kind, contact_name=excluded.contact_name,"
                    " contact_ref=excluded.contact_ref, refreshed_at=excluded.refreshed_at",
                    (person, scope, h, kind, m.get("contact_name"), m.get("contact_ref"), now),
                )
            g = str(m.get("chat_guid") or "")[:200]
            if not g:
                continue
            parts = json.dumps(sorted({str(x)[:100] for x in (m.get("participants") or [])})[:50])
            c.execute(
                "INSERT INTO text_chat (caller, scope, owner, person, chat_guid, kind, service, display_name,"
                " participants, last_inbound_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT (person, scope, chat_guid) DO UPDATE SET service=excluded.service,"
                " display_name=excluded.display_name, participants=excluded.participants,"
                " last_inbound_at=MAX(COALESCE(text_chat.last_inbound_at, ''), excluded.last_inbound_at),"
                " updated_at=excluded.updated_at",
                (
                    job["caller"],
                    scope,
                    job["owner"],
                    person,
                    g,
                    "group" if m.get("is_group") else "direct",
                    str(m.get("service") or "")[:20] or None,
                    str(m.get("group_name") or "")[:200] or None,
                    parts,
                    m.get("when") or now,
                    now,
                    now,
                ),
            )


def _seen_rows(db, job, texts: list[dict]) -> list[dict]:
    """seen_item per text; returns the texts seen for the first time (a replay adds nothing)."""
    from agent_harbor.engine.store import EngineStore

    store = EngineStore(db)
    fresh = []
    for m in texts:
        key = "msg:" + str(m.get("guid") or "")[:300]
        if key == "msg:":
            continue
        first = store.mark_seen(
            caller=job["caller"],
            scope=job["scope"],
            owner=job["owner"],
            source=SEEN_SOURCE,
            external_id=key,
            job_id=job["job_id"],
        )
        if not first:
            continue
        state = {"filtered": "filtered", "untriaged": "untriaged"}.get(m.get("state"), "new")
        with db.tx() as c:
            c.execute(
                "UPDATE seen_item SET state=? WHERE source=? AND external_id=?", (state, SEEN_SOURCE, key)
            )
        fresh.append(m)
    return fresh


def record(co, et, ok: bool, rep: dict, error: str | None) -> None:
    from agent_harbor.engine.store import EngineStore

    db = co.db
    job = EngineStore(db).job(et["job_id"])
    if job is None:
        _finish(db, et, ok, error)
        return
    with db.tx() as c:
        person = _person(c, job)
    if isinstance(rep.get("account"), dict):
        _record_account(db, job, rep["account"])
    if not ok:
        _finish(db, et, False, (error or "messages probe failed")[:300])
        if isinstance(rep.get("incident"), dict):
            _incident(co, job, rep["incident"])
        return
    _finish(db, et, True, neutral=_quiet(rep))
    if rep.get("gate") or rep.get("retry") or not isinstance(rep.get("cursor"), dict):
        return  # nothing read (hard off, schema gate, busy) or cursor kept on purpose
    texts = [m for m in (rep.get("texts") or []) if isinstance(m, dict)]
    fresh = _seen_rows(db, job, texts)
    _upkeep(db, job, person, fresh)
    fn = _m2("record_triage")
    if fn is not None and not rep.get("baseline"):
        fn(co, job, person, job["scope"], {**rep, "texts": fresh})
    cur = rep["cursor"]
    rowid = cur.get("last_rowid")
    if isinstance(rowid, int) and not isinstance(rowid, bool):
        with db.tx() as c:
            _cursor_row(c, job, db.now())
            c.execute(
                "UPDATE watch_cursor SET source=?, mail_rowid=?, store_file_id=?, updated_at=?"
                " WHERE job_id=?",
                (SOURCE, rowid, str(cur.get("file_id") or "")[:200] or None, db.now(), job["job_id"]),
            )
    if rep.get("baseline"):
        log.info("messages job %s: baseline taken at ROWID %s", job["job_id"], rowid)
    _recovered(co)


# ---- previews ----------------------------------------------------------------------------------------


def preview_lease_data(c, spec: dict, now: datetime) -> dict:
    """messages_scan: the watcher's cursor and recent seen keys for this scope (read here, by code;
    the preview never writes them back)."""
    if spec.get("awareness_preview") != "messages_scan":
        return {}
    for r in c.execute(
        "SELECT * FROM job WHERE scope=? AND status IN ('active','paused','failing')", (spec["scope"],)
    ):
        if is_messages_job(r):
            return {
                "job_id": r["job_id"],
                "cursor": _cursor_of(c, r["job_id"]),
                "seen": _seen(c, r["job_id"], now),
            }
    return {"job_id": None, "cursor": None, "seen": []}


def preview_run(cfg, eng: dict, tick=lambda: True) -> dict:
    """Worker side (worker/preview_runner.py). Rule 1 (0117 I2 fix h): role_seam, refused in the
    coordinator process."""
    from agent_harbor.role_seam import worker_attr, worker_module

    EM = worker_module("agent_harbor.worker.engine_messages")  # noqa: N806
    s = worker_attr("agent_harbor.worker.engine_email", "EngineSettings").from_env()
    if eng.get("kind") == "messages_schema":
        return EM.preview_schema(cfg, eng, s)
    return EM.preview_scan(cfg, eng, s)


# ---- operator commands -----------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    from pathlib import Path

    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database
    from agent_harbor.engine import budget as B
    from agent_harbor.engine.jobs import local_tz_name
    from agent_harbor.engine.matters import PERSONAL

    ap = argparse.ArgumentParser(prog="messages_watch")
    ap.add_argument("--db")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    cj = sub.add_parser("create-job")
    cj.add_argument("--scope", default=PERSONAL.scope)
    cj.add_argument("--caller", default=PERSONAL.caller)
    a = ap.parse_args(argv)
    p = Path(a.db) if a.db else CoordinatorConfig.from_env().db_path
    if not p.is_file():
        raise SystemExit(f"no database at {p}")
    db = Database(p)
    if db.one("SELECT 1 FROM schema_migration WHERE version=42") is None:
        raise SystemExit("migration 0042 is not applied yet (install and start the coordinator first)")
    if a.cmd == "status":
        rows = jobs(db)
        if not rows:
            print("no messages watcher job (create-job makes it)")
        for r in rows:
            cur = db.one("SELECT * FROM watch_cursor WHERE job_id=?", (r["job_id"],))
            base = cur["mail_rowid"] if cur is not None and cur["mail_rowid"] is not None else None
            print(
                f"job {r['job_id']} {r['scope']} {r['status']} last run {r['last_run_at'] or '-'}"
                f" cursor {base if base is not None else '- (baseline not taken yet)'}"
                f" account {cur['page_hash'] if cur is not None and cur['page_hash'] else '-'}"
            )
        return 0
    jid = create_job(db, caller=a.caller, scope=a.scope, owner=B.owner_of(a.scope), tz=local_tz_name())
    print(f"created job {jid}" if jid else "the messages watcher job already exists")
    return 0


if __name__ == "__main__":
    sys.exit(main())
