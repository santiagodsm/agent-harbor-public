"""Claude login outages (task 0127, fix 2) and the one "job stopped" notice (fix 3).

An expired Claude Code login makes every model call fail, and jobs would retry forever. This
module turns that into:

- ONE message per machine and outage (table login_outage, migration 0051): "Claude is logged out
  on the Mac mini. Run `claude` there and log in again (...). Paused: ...".
- The jobs that need Claude on that machine are paused (engine jobs run on the mini only), and
  exactly those are resumed by the first successful model run there; one short message says so.
- While the outage is open, a cheap login probe step runs on the mini every 15 minutes (a failed
  login costs nothing; the one successful probe is a tiny Sonnet answer), so the jobs come back
  even if nobody chats with Shelly after logging in.

Entry points (all plain code, quick, never raise out; CLAUDE.md Rule 1: no model, no process here
on the coordinator side; the probe's model step is ENQUEUED and runs in the mini worker):

    on_failure(ctx, event)          failures.HANDLERS: a record classed login_expired opens or
                                    joins the machine's outage (first one: pause + one alert)
    on_job_stopped(ctx, event)      failures.HANDLERS: a job that just went 'failing' (3 failed
                                    runs in a row) is told once: which job, the real error, what to do
    on_complete(co, agent_id, info, ok, report)
                                    Coordinator.on_complete: a successful model run ends the outage
    probe_tick(co, now)             awareness hook `login_probe` (every 300 s): queue the probe
    preview_run(cfg, eng, tick)     worker side of the probe (kind `login_check`)
    preview_delivered(co, spec, info, ok, rep)
                                    the probe's result: "login ok" ends the outage
    login_line(agent_id)            the chat line for a failed run of class login_expired

Secrets: error texts go through claude_result.clean (capped, secret patterns masked).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

from agent_harbor.claude_result import clean, is_login_error

log = logging.getLogger("agent_harbor.login_outage")

KIND = "login_check"  # awareness/preview.py registry: the probe step
PREVIEW_KINDS: frozenset[str] = frozenset({KIND})
MINI = "mini-worker"  # = engine.email_path.MINI (engine jobs and the probe run there only)
ACTOR = "login_outage"
PROBE_EVERY_S = 15 * 60
PROBE_TIMEOUT_S = 120
PROBE_OK = "login ok"
PROBE_SYSTEM = "You are a health check. Answer with the JSON object the schema asks for, nothing else."
PROBE_PROMPT = 'Return {"ok": true}.'
PROBE_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
PAUSE_KINDS = ("watch", "run")  # remind / wake never call a model
MODEL_FREE_SOURCES = frozenset({"reminders"})  # the Reminders observer is plain code
OPEN_TASK_STATES = ("queued", "assigned", "running", "reconciling", "waiting_for_approval", "blocked")
ERROR_SHOWN = 160
COOLDOWN_S = 30 * 60  # review r1: no new outage within 30 min of a passing probe on that machine
STAGGER_S = 120  # review r1: resumed overdue jobs fire 2 min apart, never all at once

MACHINES = {
    MINI: ("the Mac mini", "on the mini: `ssh mini`, then `claude`, then /login"),
    "macbook-worker": ("the MacBook", "on the MacBook: open Terminal, run `claude`, then /login"),
}


def machine(agent_id: str | None) -> str:
    return MACHINES.get(agent_id or "", ("that machine", ""))[0]


def _steps(agent_id: str | None) -> str:
    return MACHINES.get(agent_id or "", ("", "run `claude` there, then /login"))[1]


def login_line(agent_id: str | None) -> str:
    """The chat line of a run that failed because Claude is logged out (failures.first_line)."""
    return (
        f"Claude is logged out on {machine(agent_id)}, so this did not run. Log in again "
        f"({_steps(agent_id)}). The jobs that need Claude are paused and come back by themselves "
        "once it works."
    )


def _db(ctx):
    return getattr(ctx, "db", ctx)


def _now(db) -> str:
    return db.now()


def _clock(db) -> datetime:
    try:
        return db.clock()
    except Exception:  # noqa: BLE001 - a bare Database in tests
        return datetime.now(UTC)


def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def open_outage(db, agent_id: str):
    return db.one("SELECT * FROM login_outage WHERE agent_id=? AND resolved_at IS NULL", (agent_id,))


def open_outages(db) -> list:
    return db.query("SELECT * FROM login_outage WHERE resolved_at IS NULL ORDER BY outage_id")


def blocked(db, agent_id: str = MINI) -> bool:
    """True while Claude is known to be logged out on that machine (job repair stands down)."""
    try:
        return open_outage(db, agent_id) is not None
    except sqlite3.Error:
        return False


# ---- which machine -----------------------------------------------------------------------------


def _agent_of(db, event, rec) -> str:
    """The worker identity the failed run used: the event, the record, the execution of its task
    (or of the job run's task). Engine steps without any of these ran on the mini (PA 2.1)."""
    a = getattr(event, "agent_id", None) or (rec["agent_id"] if rec is not None else None)
    task_id = getattr(event, "task_id", None) or (rec["task_id"] if rec is not None else None)
    run_id = getattr(event, "run_id", None) or (rec["run_id"] if rec is not None else None)
    try:
        if not a and task_id is None and run_id is not None:
            r = db.one("SELECT task_id FROM job_run WHERE run_id=?", (int(run_id),))
            task_id = r["task_id"] if r is not None else None
        if not a and task_id is not None:
            r = db.one(
                "SELECT agent_id FROM execution WHERE task_id=? ORDER BY execution_id DESC LIMIT 1",
                (int(task_id),),
            )
            a = r["agent_id"] if r is not None else None
    except sqlite3.Error:
        pass
    return a or MINI


# ---- delivery ----------------------------------------------------------------------------------


def _post(db, text: str) -> int | None:
    """One Pilot line to the owner: the Alerts topic, else his General chat. Returns the outbound id."""
    from agent_harbor.agents import pilot_says

    try:
        row = db.any_topic_by_key("alerts")
        if row is not None:
            return db.enqueue_outbound(
                row["chat_id"], row["message_thread_id"], pilot_says(text), None, None, "alert"
            )
        from agent_harbor import profile as PF
        from agent_harbor.engine.act import OWNER

        uid = PF.ProfileStore(db).user_for_person(OWNER)
        if uid is None:
            log.warning("login outage: no Telegram user for %s; not posted: %s", OWNER, text)
            return None
        conv = db.conversation(int(db.conversation_for(uid, None, None, "General", MINI)["conversation_id"]))
        return db.enqueue_outbound(
            conv["chat_id"],
            conv["message_thread_id"] or None,
            pilot_says(text),
            conv["conversation_id"],
            None,
            "alert",
        )
    except Exception:  # noqa: BLE001 - delivery trouble must never break the failure path
        log.exception("login outage line not queued")
        return None


def _job_words(rows) -> str:
    return ", ".join(f"{r['title']} (job {r['job_id']})" for r in rows)


# ---- outage open / join ------------------------------------------------------------------------


def _latest_class(db, job_id: int) -> str | None:
    r = db.one(
        "SELECT cause_class FROM run_failure WHERE job_id=? ORDER BY failure_id DESC LIMIT 1", (int(job_id),)
    )
    return r["cause_class"] if r is not None else None


def _jobs_to_pause(db, agent_id: str) -> list:
    """Active watch / run jobs that need a model (engine jobs run on the mini only), plus 'failing'
    ones whose last failure was this login problem. Never a job he paused himself."""
    if agent_id != MINI:
        return []
    out = []
    for r in db.query(
        "SELECT * FROM job WHERE status IN ('active','failing') AND kind IN (?,?) ORDER BY job_id",
        PAUSE_KINDS,
    ):
        try:
            src = (json.loads(r["config"] or "{}") or {}).get("source")
        except (TypeError, ValueError):
            src = None
        if src in MODEL_FREE_SOURCES:
            continue
        if r["status"] == "failing" and _latest_class(db, r["job_id"]) != "login_expired":
            continue
        out.append(r)
    return out


def report_failure(db, agent_id: str, error: str | None, failure_id: int | None = None) -> int | None:
    """Open the machine's outage (pause + ONE alert) or count one more failure in it. Returns the
    outage id. Idempotent per outage: the alert is sent once (alerted_at)."""
    from agent_harbor.engine.store import EngineStore

    now = _now(db)
    err = clean(error or "", 300) or None
    retry_alert = None
    with db.tx() as c:
        row = c.execute(
            "SELECT * FROM login_outage WHERE agent_id=? AND resolved_at IS NULL", (agent_id,)
        ).fetchone()
        if row is None and _cooling_down(db, agent_id):
            log.info("login failure on %s within %ss of a passing probe: no new outage", agent_id, COOLDOWN_S)
            return None
        if row is not None:
            retry_alert = row if not row["alerted_at"] else None
            c.execute(
                "UPDATE login_outage SET failures=failures+1, last_failure_at=?,"
                " last_error=COALESCE(?, last_error),"
                " updated_at=? WHERE outage_id=?",
                (now, err, now, row["outage_id"]),
            )
            oid, new = int(row["outage_id"]), False
        else:
            try:
                cur = c.execute(
                    "INSERT INTO login_outage (agent_id, started_at, last_failure_at, failures, last_error,"
                    " first_failure_id, created_at, updated_at) VALUES (?,?,?,1,?,?,?,?)",
                    (agent_id, now, now, err, failure_id, now, now),
                )
            except sqlite3.IntegrityError:  # another path opened it a moment ago
                row = c.execute(
                    "SELECT * FROM login_outage WHERE agent_id=? AND resolved_at IS NULL", (agent_id,)
                ).fetchone()
                return int(row["outage_id"]) if row is not None else None
            oid, new = int(cur.lastrowid), True
        if new:
            paused = _jobs_to_pause(db, agent_id)
            store = EngineStore(db)
            for r in paused:
                store.set_status(int(r["job_id"]), "paused", ACTOR)
            c.execute(
                "UPDATE login_outage SET paused_jobs=? WHERE outage_id=?",
                (json.dumps([int(r["job_id"]) for r in paused]), oid),
            )
            db.audit(
                ACTOR,
                "login.outage_open",
                "ok",
                entity=f"agent:{agent_id}",
                metadata={"outage": oid, "paused": [int(r["job_id"]) for r in paused], "failure": failure_id},
            )
    if new:
        _alert(db, oid, agent_id, paused, err)
    elif retry_alert is not None:  # review r1: the first alert was not queued; try again
        _retry_alert(db, retry_alert)
    return oid


def _cooling_down(db, agent_id: str) -> bool:
    r = db.one(
        "SELECT resolved_at FROM login_outage WHERE agent_id=? AND resolved_by LIKE 'probe:%'"
        " ORDER BY outage_id DESC LIMIT 1",
        (agent_id,),
    )
    at = _parse(r["resolved_at"]) if r is not None else None
    return at is not None and (_clock(db) - at).total_seconds() < COOLDOWN_S


def _paused_rows(db, row) -> list:
    try:
        ids = [int(x) for x in json.loads(row["paused_jobs"] or "[]")]
    except (TypeError, ValueError):
        ids = []
    return [j for j in (db.one("SELECT * FROM job WHERE job_id=?", (i,)) for i in ids) if j is not None]


def _retry_alert(db, row) -> None:
    fresh = open_outage(db, row["agent_id"])
    if fresh is None or fresh["alerted_at"]:
        return
    _alert(db, int(fresh["outage_id"]), fresh["agent_id"], _paused_rows(db, fresh), fresh["last_error"])


def _alert(db, oid: int, agent_id: str, paused: list, err: str | None) -> None:
    what = (
        f"Paused until it works: {_job_words(paused)}."
        if paused
        else "No jobs were paused; chat runs there fail until then."
    )
    probe = " I check every 15 minutes and resume them by myself." if agent_id == MINI and paused else ""
    shown = f"\nError: {clean(err, ERROR_SHOWN)}" if err else ""
    text = (
        f"Claude is logged out on {machine(agent_id)}. Run `claude` there and log in again "
        f"({_steps(agent_id)}). {what}{probe}{shown}"
    )
    if _post(db, text) is not None:
        with db.tx() as c:
            c.execute(
                "UPDATE login_outage SET alerted_at=?, updated_at=? WHERE outage_id=? AND alerted_at IS NULL",
                (_now(db), _now(db), oid),
            )


def on_failure(ctx, event) -> None:
    """failures.HANDLERS entry (after the record writer). Only records of class login_expired."""
    if getattr(event, "failure_id", None) is None:
        return None
    db = _db(ctx)
    if db is None:
        return None
    from agent_harbor import failures as F

    rec = F.get(db, int(event.failure_id))
    if rec is None or rec["cause_class"] != F.CauseClass.LOGIN_EXPIRED.value:
        return None
    agent = _agent_of(db, event, rec)
    report_failure(db, agent, rec["error_text"] or event.error, int(event.failure_id))
    return None


# ---- recovery ----------------------------------------------------------------------------------


def _failing_login_jobs(db) -> list:
    """'failing' jobs whose last failure was a login problem (stopped before the outage opened,
    or by an older version): resumed with the outage's own jobs."""
    out = []
    for r in db.query("SELECT * FROM job WHERE status='failing' ORDER BY job_id"):
        if _latest_class(db, r["job_id"]) == "login_expired":
            out.append(r)
            continue
        last = db.one(
            "SELECT error FROM job_run WHERE job_id=? AND state='failed' ORDER BY run_id DESC LIMIT 1",
            (r["job_id"],),
        )
        if last is not None and is_login_error(last["error"]):
            out.append(r)
    return out


def recover(db, agent_id: str, by: str) -> bool:
    """End the machine's outage: resume exactly the jobs it paused (if still paused) and the
    'failing' jobs a login failure stopped, and say so in one line. False when nothing was open."""
    from agent_harbor.engine.store import EngineStore

    row = open_outage(db, agent_id)
    if row is None:
        return False
    store = EngineStore(db)
    now = _now(db)
    with db.tx() as c:
        cur = c.execute(
            "UPDATE login_outage SET resolved_at=?, resolved_by=?, updated_at=? WHERE outage_id=?"
            " AND resolved_at IS NULL",
            (now, by[:60], now, row["outage_id"]),
        )
        if cur.rowcount != 1:
            return False
        resumed = []
        for j in _paused_rows(db, row):
            # only a pause this outage made and nobody changed since (review r1: if he paused it
            # himself during the outage, the last status change is his, and it stays paused)
            if j["status"] == "paused" and _last_status_actor(db, int(j["job_id"])) == ACTOR:
                store.set_status(int(j["job_id"]), "active", ACTOR)  # = /job <n> resume: counter 0
                resumed.append(j)
        if agent_id == MINI:
            for j in _failing_login_jobs(db):
                store.set_status(int(j["job_id"]), "active", ACTOR)
                resumed.append(j)
        _stagger(db, resumed)
        db.audit(
            ACTOR,
            "login.outage_resolved",
            "ok",
            entity=f"agent:{agent_id}",
            metadata={
                "outage": int(row["outage_id"]),
                "by": by[:60],
                "resumed": [int(j["job_id"]) for j in resumed],
            },
        )
    if row["alerted_at"] or resumed:
        tail = f"; resumed {_job_words(resumed)}." if resumed else "."
        _post(db, f"Claude login works again on {machine(agent_id)}{tail}")
    return True


def _last_status_actor(db, job_id: int) -> str | None:
    r = db.one(
        "SELECT actor FROM audit_event WHERE operation='engine.job_status' AND entity=?"
        " ORDER BY rowid DESC LIMIT 1",
        (f"job:{job_id}",),
    )
    return r["actor"] if r is not None else None


def _stagger(db, jobs: list) -> None:
    """Resumed jobs that are overdue fire STAGGER_S apart (the scheduler would fire them all in one
    tick). Hook-fired jobs (next_run_at NULL) keep their own cadence."""
    now = _clock(db)
    n = 0
    for j in jobs:
        cur = db.one("SELECT next_run_at FROM job WHERE job_id=?", (int(j["job_id"]),))
        at = _parse(cur["next_run_at"]) if cur is not None else None
        if at is None or at > now:
            continue
        n += 1
        when = (now + timedelta(seconds=STAGGER_S * n)).astimezone(UTC).isoformat().replace("+00:00", "Z")
        with db.tx() as c:
            c.execute("UPDATE job SET next_run_at=? WHERE job_id=?", (when, int(j["job_id"])))


def _started_after(db, info: dict, since) -> bool:
    """Review r1: only a run that started after the outage began proves the login works again."""
    start = _parse(since)
    if start is None:
        return False
    eid = info.get("execution_id")
    ex = db.one("SELECT leased_at FROM execution WHERE execution_id=?", (int(eid),)) if eid else None
    t = _parse(ex["leased_at"]) if ex is not None else None
    if t is None and info.get("task_id") is not None:
        tr = db.one("SELECT created_at FROM task WHERE task_id=?", (int(info["task_id"]),))
        t = _parse(tr["created_at"]) if tr is not None else None
    return t is not None and t >= start


def _model_ran(info: dict, report: dict | None) -> bool:
    rep = report if isinstance(report, dict) else {}
    if info.get("kind") == "local":  # a local (Ollama) model says nothing about Claude's login
        return False
    for key in ("num_turns", "cost_usd"):
        v = rep.get(key) if rep.get(key) is not None else info.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return True
    return False


def on_complete(co, agent_id: str, info: dict, ok: bool, report: dict | None) -> None:
    """Coordinator.on_complete: a successful model run on a machine with an open outage ends it."""
    try:
        if not ok or not agent_id or not _model_ran(info, report):
            return
        db = co.db
        row = open_outage(db, agent_id)
        if row is None or not _started_after(db, info, row["started_at"]):
            return
        recover(db, agent_id, f"run:{info.get('task_id')}")
    except Exception:  # noqa: BLE001 - never breaks completion handling
        log.exception("login recovery check failed")


# ---- the probe (mini only) ---------------------------------------------------------------------


def _probe_open(db, task_id) -> bool:
    if task_id is None:
        return False
    r = db.one("SELECT status FROM task WHERE task_id=?", (int(task_id),))
    return r is not None and r["status"] in OPEN_TASK_STATES


def enqueue_probe(co) -> int:
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.act import DEFAULT_CALLER, DEFAULT_SCOPE, OWNER
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY

    db = co.db
    spec = {
        PV.SPEC_KEY: KIND,
        "args": {},
        "deliver": PV.DELIVER_OWNER,
        "person": OWNER,
        "scope": DEFAULT_SCOPE,
        "caller": DEFAULT_CALLER,
    }
    chat = int(co.cfg.authorized_user_id)
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(
        conv, json.dumps(spec, sort_keys=True), MINI, kind="chat", capability_class=PV.PREVIEW_CLASS
    )
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
    db.audit(ACTOR, "login.probe", "queued", entity=f"task:{tid}")
    return tid


def probe_tick(co, now: datetime | None = None) -> list[int]:
    """Hook `login_probe` (every 300 s, no switch: it acts only while an outage is open)."""
    db = co.db
    now = now or _clock(db)
    out = []
    for row in open_outages(db):
        if not row["alerted_at"]:
            _retry_alert(db, row)
        if row["agent_id"] != MINI or _probe_open(db, row["probe_task_id"]):
            continue
        last = _parse(row["probe_at"]) or _parse(row["started_at"])
        if last is not None and now - last < timedelta(seconds=PROBE_EVERY_S):
            continue
        tid = enqueue_probe(co)
        with db.tx() as c:
            c.execute(
                "UPDATE login_outage SET probe_task_id=?, probe_at=?, updated_at=? WHERE outage_id=?",
                (tid, now.astimezone(UTC).isoformat().replace("+00:00", "Z"), db.now(), row["outage_id"]),
            )
        out.append(tid)
    return out


def _session(cfg, system, prompt_text, schema, model, timeout_s, tick):
    from agent_harbor.role_seam import worker_attr

    run = worker_attr("agent_harbor.worker.engine_learn", "run_session")
    return run(cfg, system, prompt_text, schema, model, timeout_s, tick)


SESSION = _session  # tests replace it


def preview_run(cfg, eng: dict, tick=lambda: True) -> dict:
    """Worker side: one tiny restricted session. A logged-out Claude fails before any model call
    (no cost). Text: "login ok" or "login failed: <reason>". Never raises."""
    from agent_harbor.awareness import models as M

    out = {"model_run": False, "model": None, "cost_usd": None}
    model = M.check_lease_model(eng.get("model"), "replan_diagnose")
    out["model"] = model
    try:
        _ans, cost = SESSION(
            cfg, PROBE_SYSTEM, PROBE_PROMPT, PROBE_SCHEMA, model, PROBE_TIMEOUT_S, tick
        )
    except Exception as e:  # noqa: BLE001 - the failure is the answer
        out["text"] = f"login failed: {clean(str(e), 300)}"
        return out
    out.update(model_run=True, cost_usd=cost, text=PROBE_OK)
    return out


def preview_delivered(co, spec: dict, info: dict, ok: bool, rep: dict) -> None:
    """The probe's result (awareness/preview.on_complete, deliver telegram). Nothing is posted
    unless the login works again (then recover() posts its one line)."""
    db = co.db
    text = str((rep or {}).get("text") or "")
    row = open_outage(db, MINI)
    if ok and text == PROBE_OK:
        if row is not None and _started_after(db, info, row["started_at"]):
            recover(db, MINI, f"probe:{info.get('task_id')}")
        return
    if row is not None:
        with db.tx() as c:
            c.execute(
                "UPDATE login_outage SET last_error=COALESCE(?, last_error), updated_at=? WHERE outage_id=?",
                (clean(text, 300) or None, db.now(), row["outage_id"]),
            )


# ---- fix 3: a job that stopped ------------------------------------------------------------------


def on_job_stopped(ctx, event) -> None:
    """failures.HANDLERS entry: a job run that moved the job to 'failing' (FAILING_AFTER failed
    runs in a row; the job no longer fires). ONE line: which job, the real error, what to do.
    Login failures are the outage's message instead; school jobs tell their own pause."""
    if getattr(event, "origin", None) != "job" or getattr(event, "job_status", None) != "failing":
        return None
    db = _db(ctx)
    if db is None or event.job_id is None:
        return None
    from agent_harbor import failures as F
    from agent_harbor.engine import jobs as J

    rec = F.get(db, int(event.failure_id)) if event.failure_id is not None else None
    err = (rec["error_text"] if rec is not None else None) or event.error or ""
    if (rec is not None and rec["cause_class"] == F.CauseClass.LOGIN_EXPIRED.value) or is_login_error(err):
        return None
    job = db.one("SELECT * FROM job WHERE job_id=?", (int(event.job_id),))
    if job is None:
        return None
    try:
        src = (json.loads(job["config"] or "{}") or {}).get("source")
    except (TypeError, ValueError):
        src = None
    if src == "school":
        return None
    try:
        from agent_harbor import job_repair

        repairing = bool(job_repair._switch_on())
    except Exception:  # noqa: BLE001
        repairing = False
    todo = (
        "I am checking whether I can repair it myself; if not, fix the cause and send "
        f"/job {job['job_id']} resume."
        if repairing
        else f"Fix the cause, then send /job {job['job_id']} resume."
    )
    shown = clean(err, ERROR_SHOWN) or "no error text"
    _post(
        db,
        f"Job {job['job_id']} ({job['title']}) stopped after {J.FAILING_AFTER} failed runs in a row. "
        f"Last error: {shown}. {todo}",
    )
    return None
