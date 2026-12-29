"""Engine store: the engine tables in agent.sqlite (migration 0017; the design notes, 2.3).

Caller-neutral (PA 2.7): no Telegram objects. Every row carries caller, scope and owner. The same
class works on family.sqlite later (same schema, other Database). Only plain SQL through the
coordinator's single-writer `Database`; no processes, no network, no model (CLAUDE.md Rule 1).
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from agent_harbor.db.repository import Database, iso, parse_iso
from agent_harbor.engine import jobs as J


@dataclass
class JobSpec:
    """What a caller asks for. caller/scope/owner are resolved by the coordinator from the bot,
    chat and sender, never taken from model text (PA 2.7)."""

    caller: str
    scope: str
    owner: str
    creator: str
    kind: str
    title: str
    schedule: str
    tz: str
    brief: str = ""
    config: dict = field(default_factory=dict)
    catch_up: str = "once"
    grace_s: int | None = None  # None = the kind's default (jobs.default_grace_s)
    matter_id: int | None = None


class EngineStore:
    def __init__(self, db: Database, rng: random.Random | None = None):
        self.db = db
        self.rng = rng  # tests pin the offset; production uses SystemRandom

    # ---- jobs -----------------------------------------------------------------------------------

    def create_job(self, spec: JobSpec) -> int:
        """Validate and insert a job. Raises ValueError/ScheduleError on bad input and
        JobLimitExceeded when an agent asks beyond decision 10 (she must ask the owner)."""
        J.check_ident("caller", spec.caller)
        J.check_scope(spec.scope)
        J.check_ident("owner", spec.owner)
        J.check_ident("creator", spec.creator)
        if spec.kind not in J.KINDS:
            raise ValueError(f"kind must be one of {J.KINDS}")
        if spec.catch_up not in J.CATCH_UP:
            raise ValueError(f"catch_up must be one of {J.CATCH_UP}")
        title = (spec.title or "").strip()
        if not title or len(title) > 200:
            raise ValueError("title must be 1-200 characters")
        if len(spec.brief) > 8000:
            raise ValueError("brief too long")
        config = json.loads(J.dump_config(spec.config))
        now_dt = self.db.clock()
        now = iso(now_dt)
        sched = J.parse_schedule(spec.schedule, spec.tz, anchor=now_dt)
        first = sched.next_after(now_dt)
        if first is None:
            raise J.ScheduleError("that time is already past")
        try:
            return self._insert_job(spec, title, sched, first, config, now)
        except J.JobLimitExceeded as e:
            # audited after the rollback, so the refusal is on record
            self.db.audit(
                spec.creator,
                "engine.job_create",
                "refused",
                metadata={
                    "caller": spec.caller,
                    "scope": spec.scope,
                    "kind": spec.kind,
                    "reasons": e.reasons,
                },
            )
            raise

    def _insert_job(
        self, spec: JobSpec, title: str, sched: J.Schedule, first: datetime, config: dict, now: str
    ) -> int:
        with self.db.tx() as c:
            active = c.execute(
                "SELECT COUNT(*) FROM job WHERE scope=? AND status='active'", (spec.scope,)
            ).fetchone()[0]
            reasons = J.limit_violations(
                creator=spec.creator,
                kind=spec.kind,
                sched=sched,
                config=config,
                active_in_scope=active,
            )
            if reasons:
                raise J.JobLimitExceeded(reasons)
            offset = J.pick_offset_s(spec.kind, sched, self.rng)
            grace = spec.grace_s if spec.grace_s is not None else J.default_grace_s(spec.kind, sched)
            cur = c.execute(
                "INSERT INTO job (caller, scope, owner, creator, kind, title, schedule, tz, anchor_at,"
                " offset_s, catch_up, grace_s, brief, config, matter_id, status, next_slot, next_run_at,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?,?)",
                (
                    spec.caller,
                    spec.scope,
                    spec.owner,
                    spec.creator,
                    spec.kind,
                    title,
                    sched.text,
                    spec.tz,
                    now,
                    offset,
                    spec.catch_up,
                    grace,
                    spec.brief,
                    json.dumps(config, sort_keys=True),
                    spec.matter_id,
                    iso(first),
                    iso(fire_time(first, offset)),
                    now,
                    now,
                ),
            )
            job_id = int(cur.lastrowid)
            self.db.audit(
                spec.creator,
                "engine.job_create",
                "ok",
                entity=f"job:{job_id}",
                metadata={"caller": spec.caller, "scope": spec.scope, "kind": spec.kind},
            )
            return job_id

    def job(self, job_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM job WHERE job_id=?", (job_id,))

    def due_jobs(self, now: datetime, kinds: tuple[str, ...] = J.KINDS, limit: int = 50) -> list[sqlite3.Row]:
        """Active jobs of these kinds whose firing time has come (index job_due: the idle tick).
        Kinds without a handler are not asked for, so they cannot crowd out the others."""
        kinds = tuple(k for k in kinds if k in J.KINDS) or ("",)
        return self.db.query(
            "SELECT * FROM job WHERE status='active' AND next_run_at <= ?"
            f" AND kind IN ({','.join('?' * len(kinds))}) ORDER BY next_run_at LIMIT ?",
            (iso(now), *kinds, limit),
        )

    def set_status(self, job_id: int, status: str, actor: str) -> None:
        """Pause, resume, cancel. Resuming a 'failing' job clears its failure count."""
        if status not in J.STATUSES:
            raise ValueError(f"status must be one of {J.STATUSES}")
        with self.db.tx() as c:
            extra = ", consecutive_failures=0" if status == "active" else ""
            c.execute(
                f"UPDATE job SET status=?, updated_at=?{extra} WHERE job_id=?",
                (status, self.db.now(), job_id),
            )
            self.db.audit(
                actor, "engine.job_status", "ok", entity=f"job:{job_id}", metadata={"status": status}
            )

    def advance(
        self, job_id: int, last_slot: datetime | None, next_slot: datetime | None, offset_s: int
    ) -> None:
        """Move a job past a handled slot. No next slot (one-time job) -> status 'done'."""
        now = self.db.now()
        with self.db.tx() as c:
            if next_slot is None:
                c.execute(
                    "UPDATE job SET status=CASE WHEN status='active' THEN 'done' ELSE status END,"
                    " next_slot=NULL, next_run_at=NULL, last_slot=COALESCE(?, last_slot),"
                    " last_run_at=?, updated_at=? WHERE job_id=?",
                    (iso(last_slot) if last_slot else None, now, now, job_id),
                )
            else:
                c.execute(
                    "UPDATE job SET next_slot=?, next_run_at=?, last_slot=COALESCE(?, last_slot),"
                    " last_run_at=?, updated_at=? WHERE job_id=?",
                    (
                        iso(next_slot),
                        iso(fire_time(next_slot, offset_s)),
                        iso(last_slot) if last_slot else None,
                        now,
                        now,
                        job_id,
                    ),
                )

    # ---- runs -----------------------------------------------------------------------------------

    def insert_run(self, job: sqlite3.Row, slot: datetime, state: str, late: bool) -> int | None:
        """One row per (job, slot). Returns None when the slot already has a run (a restart after
        a crash, or two coordinators): that slot is never fired twice."""
        with self.db.tx() as c:  # re-entrant: joins the scheduler's transaction
            cur = c.execute(
                "INSERT OR IGNORE INTO job_run (job_id, caller, scope, owner, slot, state, late, fired_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    job["job_id"],
                    job["caller"],
                    job["scope"],
                    job["owner"],
                    iso(slot),
                    state,
                    int(late),
                    self.db.now(),
                ),
            )
            return int(cur.lastrowid) if cur.rowcount == 1 else None

    def run(self, run_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM job_run WHERE run_id=?", (run_id,))

    def runs(self, job_id: int) -> list[sqlite3.Row]:
        return self.db.query("SELECT * FROM job_run WHERE job_id=? ORDER BY slot", (job_id,))

    def set_run_task(self, run_id: int, task_id: int | None) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE job_run SET task_id=? WHERE run_id=?", (task_id, run_id))

    def finish_run(
        self, run_id: int, ok: bool, error: str | None = None, *, neutral: bool = False
    ) -> str | None:
        """Record a run's outcome. FAILING_AFTER failures in a row -> the job goes 'failing'
        (stops firing, shows in the digest; PA 2.4). Returns the job's new status if it changed.
        neutral (task 0127): an ok run that did not do the job's real work (a gate, a deterministic
        wait) keeps the failure count, so failures with waits in between still stop the job (job 9
        alternated failed runs and M2 waits and its count kept going back to 0). A quiet good run
        (nothing new) is a real success and resets it.
        Transient failures (usage limit, timeout, network, a lost lease; failures.classify) are
        recorded but never count toward stopping a job (review r1: overnight blips must not stop
        a watcher for good)."""
        now = self.db.now()
        with self.db.tx() as c:
            r = c.execute("SELECT job_id, state FROM job_run WHERE run_id=?", (run_id,)).fetchone()
            if r is None:
                raise ValueError(f"no run {run_id}")
            if r["state"] in ("ok", "failed", "skipped"):
                return None  # already final: a duplicate report changes nothing
            c.execute(
                "UPDATE job_run SET state=?, error=?, finished_at=? WHERE run_id=?",
                ("ok" if ok else "failed", (error or "")[:500] or None, now, run_id),
            )
            if ok:
                if not neutral:
                    c.execute(
                        "UPDATE job SET consecutive_failures=0, updated_at=? WHERE job_id=?",
                        (now, r["job_id"]),
                    )
                return None
            from agent_harbor import failures as F

            if F.classify({"error_text": error or ""}) is not F.CauseClass.TRANSIENT:
                c.execute(
                    "UPDATE job SET consecutive_failures=consecutive_failures+1, updated_at=? WHERE job_id=?",
                    (now, r["job_id"]),
                )
            j = c.execute(
                "SELECT status, consecutive_failures FROM job WHERE job_id=?", (r["job_id"],)
            ).fetchone()
            changed = None
            if j["status"] == "active" and j["consecutive_failures"] >= J.FAILING_AFTER:
                c.execute("UPDATE job SET status='failing', updated_at=? WHERE job_id=?", (now, r["job_id"]))
                self.db.audit(
                    "engine",
                    "engine.job_failing",
                    "ok",
                    entity=f"job:{r['job_id']}",
                    metadata={"failures": j["consecutive_failures"], "error": (error or "")[:200]},
                )
                changed = "failing"
        # task 0099 (N0): the job failure hook (F1 records it, F3 repairs it); never raises
        from agent_harbor import failures

        failures.job_run_failed(self.db, run_id, int(r["job_id"]), error, changed)
        return changed

    # ---- reminders ------------------------------------------------------------------------------

    def add_reminder(
        self,
        *,
        caller: str,
        scope: str,
        owner: str,
        text: str,
        due_at: datetime,
        job_id: int | None = None,
        run_id: int | None = None,
        matter_id: int | None = None,
    ) -> int:
        J.check_ident("caller", caller)
        J.check_scope(scope)
        J.check_ident("owner", owner)
        text = (text or "").strip()
        if not text or len(text) > 2000:
            raise ValueError("reminder text must be 1-2000 characters")
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO reminder (caller, scope, owner, job_id, run_id, matter_id, text, due_at,"
                " state, created_at) VALUES (?,?,?,?,?,?,?,?,'pending',?)",
                (caller, scope, owner, job_id, run_id, matter_id, text, iso(due_at), self.db.now()),
            )
            return int(cur.lastrowid)

    def due_reminders(self, now: datetime, limit: int = 50) -> list[sqlite3.Row]:
        return self.db.query(
            "SELECT * FROM reminder WHERE state='pending' AND due_at <= ? ORDER BY due_at LIMIT ?",
            (iso(now), limit),
        )

    def mark_reminder(self, reminder_id: int, state: str, late: bool = False) -> None:
        with self.db.tx() as c:
            c.execute(
                "UPDATE reminder SET state=?, late=?, delivered_at=? WHERE reminder_id=? AND state='pending'",
                (state, int(late), self.db.now(), reminder_id),
            )

    def reminder(self, reminder_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM reminder WHERE reminder_id=?", (reminder_id,))

    def folded_reminders(self, scope: str) -> list[sqlite3.Row]:
        """Reminders too late to send on their own; the digest (W13) shows them."""
        return self.db.query(
            "SELECT * FROM reminder WHERE scope=? AND state='folded' ORDER BY due_at", (scope,)
        )

    # ---- watchers: seen items and cursors (used by the probes, W15) ----------------------------

    def mark_seen(
        self, *, caller: str, scope: str, owner: str, source: str, external_id: str, job_id: int | None = None
    ) -> bool:
        """True the first time (source, external_id) is seen: such an item is triaged once."""
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO seen_item (caller, scope, owner, source, external_id, job_id,"
                " first_seen_at) VALUES (?,?,?,?,?,?,?)",
                (caller, scope, owner, source, external_id, job_id, self.db.now()),
            )
            return cur.rowcount == 1

    def cursor(self, job_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM watch_cursor WHERE job_id=?", (job_id,))

    def set_cursor(self, job: sqlite3.Row, source: str, **values) -> None:
        allowed = {"mail_rowid", "store_file_id", "page_hash", "snapshot_path"}
        bad = set(values) - allowed
        if bad:
            raise ValueError(f"unknown cursor fields {sorted(bad)}")
        cols = sorted(values)
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO watch_cursor (job_id, caller, scope, owner, source, updated_at"
                + "".join(f", {k}" for k in cols)
                + ") VALUES (?,?,?,?,?,?"
                + ",?" * len(cols)
                + ") ON CONFLICT (job_id) DO UPDATE SET source=excluded.source,"
                + " updated_at=excluded.updated_at"
                + "".join(f", {k}=excluded.{k}" for k in cols),
                (
                    job["job_id"],
                    job["caller"],
                    job["scope"],
                    job["owner"],
                    source,
                    self.db.now(),
                    *[values[k] for k in cols],
                ),
            )

    # ---- actions (executor, W15) ----------------------------------------------------------------

    @staticmethod
    def idempotency_key(type_: str, target: str, payload: dict) -> str:
        """PA 2.3: hash of type + target + payload; the same effect always gets the same key."""
        body = json.dumps({"type": type_, "target": target, "payload": payload}, sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()

    def propose_action(
        self, *, caller: str, scope: str, owner: str, origin: str, type_: str, target: str, payload: dict
    ) -> tuple[int, bool]:
        """Record a proposed action once. Returns (action_id, created)."""
        key = self.idempotency_key(type_, target, payload)
        body = json.dumps(payload, sort_keys=True)
        now = self.db.now()
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO engine_action (caller, scope, owner, origin, type, payload,"
                " payload_hash, idempotency_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    caller,
                    scope,
                    owner,
                    origin,
                    type_,
                    body,
                    hashlib.sha256(body.encode()).hexdigest(),
                    key,
                    now,
                    now,
                ),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = c.execute("SELECT action_id FROM engine_action WHERE idempotency_key=?", (key,)).fetchone()
            return int(row["action_id"]), False


def fire_time(slot: datetime, offset_s: int) -> datetime:
    """The firing time of a slot: the slot plus the job's fixed offset (PA 2.4)."""
    return slot + timedelta(seconds=offset_s)


def slot_of(job: sqlite3.Row) -> datetime | None:
    return parse_iso(job["next_slot"]) if job["next_slot"] else None
