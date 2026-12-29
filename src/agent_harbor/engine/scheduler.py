"""Engine scheduler: one tick every 30 s in the coordinator (the design notes, 2.3, 2.4).

CLAUDE.md Rule 1 (meaning 2): the coordinator never runs a model and never starts a process. The
tick only reads and writes agent.sqlite. Firing a job means: insert its `job_run` (unique on job
and slot), call the handler registered for the job's kind (DB-only: it creates a task, a reminder
row, ...), and compute the next slot in code. Model work happens later inside a worker.

The tick runs in a thread (`asyncio.to_thread`), never on the asyncio loop, like the incident
ingest. An idle tick is two indexed SELECTs (due jobs, due reminders) that return nothing; the
maintenance flags are only looked at when something is due.

What fires:
- Jobs: `active` jobs whose `next_run_at` (slot + fixed 0-4 min offset) has come. A slot more than
  LATE_S past its firing time was missed (coordinator down, maintenance window): catch_up 'once'
  fires the latest missed slot once if it is within the job's grace (NULL grace = always), marked
  late; 'skip' records a 'skipped' run and fires nothing. One-time jobs go 'done' after their slot.
- Kinds with no handler registered are left untouched (they fire once a later package registers
  one). `remind` is built in: it creates a `reminder` row for the slot.
- Reminders: due `pending` reminders are delivered through `deliver_reminder` (the coordinator
  wires it to an outbox message). Later than LATE_S: the text gets " (late)". Later than 12 h:
  not sent, `folded` for the next digest (PA 2.3).
- Nothing fires while `harbor_coordinator` or `harbor_worker` has a fresh maintenance flag
  (the design notes); the slots stay due and are caught up after the window.
- A handler that raises fails the run; FAILING_AFTER failures in a row -> the job goes 'failing'.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from agent_harbor.db.repository import parse_iso
from agent_harbor.engine import jobs as J
from agent_harbor.engine.store import EngineStore, fire_time

log = logging.getLogger("agent_harbor.engine")

TICK_S = 30.0  # PA 2.1: every 30 s
LATE_S = 120  # a slot fired more than this after its time counts as missed (4 ticks)
REMINDER_FOLD_S = 12 * 3600  # PA 2.3: later than 12 h -> folded into the next digest
LATE_MARK = " (late)"
WINDOW_SERVICES = ("harbor_coordinator", "harbor_worker")  # PA 2.3: either one pauses the engine
MAX_WINDOW_AHEAD_S = 7200 + 60  # selfheal ignores flags more than 2 h ahead; so do we
MAX_FLAG_BYTES = 512

# handler(job_row, run_id) -> task_id or None. DB-only (Rule 1): it runs inside the tick's
# transaction, so a crash before commit leaves no run and the slot fires after the restart.
Handler = Callable[..., "int | None"]
# deliver(reminder_row, text) -> None. DB-only too (enqueue an outbound message).
Deliver = Callable[..., None]


def maintenance_window(directory: Path, now_epoch: float, services=WINDOW_SERVICES) -> str | None:
    """The first service with a fresh maintenance flag, or None.

    Same reading as selfheal's harbor_maint (OPERATIONS 10): `<service>.until`, line 1 the expiry
    in epoch seconds (digits, at most 12). Ignored: a symlink, a file not owned by us, unreadable,
    expired, or more than 2 h ahead. Plain lstat + a 512-byte read on the internal disk.
    """
    for svc in services:
        p = directory / f"{svc}.until"
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            continue
        try:
            with open(p, "rb") as f:
                first = f.read(MAX_FLAG_BYTES).split(b"\n", 1)[0].strip()
        except OSError:
            continue
        if not first.isdigit() or len(first) > 12:
            continue
        until = int(first)
        if now_epoch < until <= now_epoch + MAX_WINDOW_AHEAD_S:
            return svc
    return None


class Engine:
    def __init__(
        self,
        store: EngineStore,
        maintenance_dir: Path,
        *,
        handlers: dict[str, Handler] | None = None,
        deliver_reminder: Deliver | None = None,
    ):
        self.store = store
        self.db = store.db
        self.maintenance_dir = Path(maintenance_dir)
        self.handlers: dict[str, Handler] = {"remind": self._remind}
        self.handlers.update(handlers or {})
        self.deliver_reminder = deliver_reminder
        self._last_tick: float | None = None  # time.monotonic() at the end of the last tick
        self._said: set = set()  # log-once keys
        self._lock = threading.Lock()  # one tick at a time

    # ---- health ---------------------------------------------------------------------------------

    def tick_age_s(self) -> float | None:
        """Seconds since the last completed tick (/healthz engine_tick_age_s); None before the first."""
        if self._last_tick is None:
            return None
        return round(time.monotonic() - self._last_tick, 1)

    # ---- the tick -------------------------------------------------------------------------------

    def tick(self) -> dict:
        """One scheduler round. Returns counts (for logs and tests)."""
        with self._lock:
            out = {"fired": 0, "skipped": 0, "reminders": 0, "folded": 0, "paused": None}
            now = self.db.clock()
            jobs = self.store.due_jobs(now, tuple(self.handlers))
            reminders = self.store.due_reminders(now)
            if jobs or reminders:
                svc = maintenance_window(self.maintenance_dir, now.timestamp())
                if svc is not None:
                    out["paused"] = svc
                    if ("window", svc) not in self._said:
                        self._said.add(("window", svc))
                        log.info("engine: %s in a maintenance window; nothing fires until it ends", svc)
                else:
                    self._said = {k for k in self._said if k[0] != "window"}
                    for job in jobs:
                        self._job(job, now, out)
                    # reminders created by remind jobs in this tick are delivered now too
                    for r in self.store.due_reminders(now):
                        self._reminder(r, now, out)
            self._last_tick = time.monotonic()
            return out

    def _job(self, job, now: datetime, out: dict) -> None:
        kind = job["kind"]
        handler = self.handlers.get(kind)
        if handler is None:
            if ("nohandler", job["job_id"]) not in self._said:
                self._said.add(("nohandler", job["job_id"]))
                log.warning(
                    "engine: job %d is due but no handler for kind %r yet; left due", job["job_id"], kind
                )
            return
        try:
            sched = J.job_schedule(job)
        except (J.ScheduleError, ValueError) as e:  # a bad row must not stop the others
            log.error("engine: job %d has an unreadable schedule (%s); marked failing", job["job_id"], e)
            self.store.set_status(job["job_id"], "failing", "engine")
            self._failed_without_run(job, f"unreadable schedule: {e}")
            return
        slot = parse_iso(job["next_slot"])
        offset = int(job["offset_s"])
        # the latest slot that has come (catch-up after downtime collapses to one run)
        target = sched.last_at_or_before(now - timedelta(seconds=offset), slot)
        late = (now - fire_time(target, offset)).total_seconds() > LATE_S
        fire = True
        if late:
            if job["catch_up"] == "skip":
                fire = False
            elif job["grace_s"] is not None and (now - target).total_seconds() > int(job["grace_s"]):
                fire = False
        nxt = sched.next_after(target)
        with self.db.tx() as c:
            if not fire:
                self.store.insert_run(job, target, "skipped", late=True)
                self.store.advance(job["job_id"], target, nxt, offset)
                out["skipped"] += 1
                return
            run_id = self.store.insert_run(job, target, "dispatched", late=late)
            self.store.advance(job["job_id"], target, nxt, offset)
            if run_id is None:  # this slot already has a run (restart): never fire it twice
                return
            # The handler runs inside a savepoint: if it raises, its writes are undone but the run
            # (marked failed) and the advanced schedule stay.
            c.execute("SAVEPOINT engine_handler")
            try:
                task_id = handler(job, run_id)
            except Exception as e:  # noqa: BLE001 - one job's failure must not stop the tick
                c.execute("ROLLBACK TO engine_handler")
                c.execute("RELEASE engine_handler")
                log.exception("engine: job %d handler failed", job["job_id"])
                self.store.finish_run(run_id, False, f"{type(e).__name__}: {e}")
            else:
                c.execute("RELEASE engine_handler")
                if task_id is not None:
                    self.store.set_run_task(run_id, task_id)
            out["fired"] += 1

    def _failed_without_run(self, job, error: str) -> None:
        """Task 0102 (F3): a job that fails before any run exists (its schedule cannot be read)
        still reaches the failure hooks (F1 records it, F3 repairs it). Every run failure goes
        through EngineStore.finish_run, which calls failures.job_run_failed itself. Never raises."""
        from agent_harbor import failures, profile

        try:
            ev = failures.FailureEvent(
                origin="job",
                person=profile.person_of_scope(self.db.conn, job["scope"]),
                scope=job["scope"],
                caller=job["caller"],
                owner=job["owner"],
                job_id=int(job["job_id"]),
                error=error[: failures.ERROR_CAP],
                job_status="failing",
            )
            failures.fire(self.db, ev)
        except Exception:  # noqa: BLE001 - the hook must never stop the tick
            log.exception("engine: failure hook for job %d failed", job["job_id"])

    def _remind(self, job, run_id: int) -> None:
        """Built-in handler for `remind` jobs: a reminder row for the slot (no worker, no model)."""
        run = self.store.run(run_id)
        self.store.add_reminder(
            caller=job["caller"],
            scope=job["scope"],
            owner=job["owner"],
            text=job["brief"] or job["title"],
            due_at=parse_iso(run["slot"]),
            job_id=job["job_id"],
            run_id=run_id,
            matter_id=job["matter_id"],
        )
        self.store.finish_run(run_id, True)  # the run's work (creating the reminder) is done
        return None

    def _reminder(self, r, now: datetime, out: dict) -> None:
        age = (now - parse_iso(r["due_at"])).total_seconds()
        if age > REMINDER_FOLD_S:
            self.store.mark_reminder(r["reminder_id"], "folded", late=True)
            out["folded"] += 1
            return
        if self.deliver_reminder is None:
            if ("nodeliver",) not in self._said:
                self._said.add(("nodeliver",))
                log.warning("engine: reminders due but no delivery wired; left pending")
            return
        late = age > LATE_S
        text = r["text"] + (LATE_MARK if late else "")
        try:
            with self.db.tx():  # delivery and 'sent' commit together, or neither does
                self.deliver_reminder(r, text)
                self.store.mark_reminder(r["reminder_id"], "sent", late=late)
        except Exception:  # noqa: BLE001 - stays pending, retried next tick
            log.exception("engine: reminder %d not delivered", r["reminder_id"])
            return
        out["reminders"] += 1


async def engine_loop(engine: Engine, stop: asyncio.Event, interval: float = TICK_S) -> None:
    """Coordinator task: tick every `interval` seconds in a worker thread, never on the loop."""
    while not stop.is_set():
        try:
            res = await asyncio.to_thread(engine.tick)
            if res["fired"] or res["reminders"] or res["folded"] or res["skipped"]:
                log.info("engine tick: %s", res)
        except Exception:  # noqa: BLE001 - one bad round must not stop the loop
            log.exception("engine tick failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval)
