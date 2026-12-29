"""Coordinator side of the profile learning job (task 0070; the design notes).

DB work only (CLAUDE.md Rule 1: no process, no model, no network here). The Sent-mail reading and
the restricted sessions run on the mini worker (`agent_harbor.worker.engine_profile`).

- The job: a `run` job with config {"source": "style"}, weekly (Sunday 04:00 local, before the
  18:00 review), created by `engine.profile_admin create-job`. Its first run (no learn state yet)
  is the backfill: the last `backfill_days` (365) of Sent mail, at most `backfill_limit` (400)
  emails. Later runs read only mail sent since the previous run, at most `limit` (150).
- `fire`: the scheduler's run handler for it: one engine task (capability engine_email, the mini
  worker only; Mail's store needs the worker's Full Disk Access), unless the previous run is open.
- `style_lease`: the lease's `engine` field (from the tables, never from model text): cursor,
  caps, budget, the current profile (writing sections) and his unused corrections.
- `record`: the worker's report: engine budget usage, PROPOSED changes (pending, never applied
  here), corrections marked used, the cursor, the run outcome, and one line in the Matters topic
  outside quiet hours when there is something to approve.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from agent_harbor import profile as PF
from agent_harbor.awareness.models import lease_model  # task 0077
from agent_harbor.engine import budget as B
from agent_harbor.engine import matters as M
from agent_harbor.engine import style as ST
from agent_harbor.engine.store import EngineStore

log = logging.getLogger("agent_harbor.engine.profile_path")

SOURCE = "style"
OPEN_TASK_STATES = ("queued", "assigned", "running", "reconciling", "waiting_for_approval", "blocked")
DEFAULTS = {
    "backfill_days": 365,
    "backfill_limit": 400,
    "limit": 150,
    "model": ST.DEFAULT_MODEL,
    "timeout_s": ST.DEFAULT_TIMEOUT_S,
}
_NUM = {
    "backfill_days": (1, 3650),
    "backfill_limit": (1, 400),
    "limit": (1, 400),
    "timeout_s": (30, 600),
}


def is_style(job) -> bool:
    try:
        return json.loads(job["config"] or "{}").get("source") == SOURCE
    except (TypeError, ValueError, KeyError):
        return False


def settings(cfg: dict) -> dict:
    """The job's settings within bounds (a bad value falls back to the default)."""
    out = dict(DEFAULTS)
    for k, (lo, hi) in _NUM.items():
        v = cfg.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi:
            out[k] = type(DEFAULTS[k])(v)
    if cfg.get("model") in ("sonnet", "opus"):  # model policy 2026-10-28: never Haiku
        out["model"] = cfg["model"]
    return out


def style_lease(c, et, job, now: datetime | None = None) -> dict:
    """Inside Database.lease_next's transaction (sqlite3 connection)."""
    now = now or datetime.now(UTC)
    closed = {"mode": "closed", "job_id": et["job_id"], "run_id": et["run_id"]}
    if job["status"] not in ("active", "failing"):
        return {**closed, "decision": "job not active"}
    person = job["owner"]
    if c.execute("SELECT 1 FROM profile_person WHERE person=?", (person,)).fetchone() is None:
        return {**closed, "decision": "no profile for this person"}
    cfg = settings(json.loads(job["config"] or "{}"))
    st = c.execute("SELECT * FROM profile_learn_state WHERE person=?", (person,)).fetchone()
    first = st is None or st["last_sent_at"] is None
    v = c.execute(
        "SELECT content FROM profile_version WHERE person=? ORDER BY version_id DESC LIMIT 1", (person,)
    ).fetchone()
    profile_text = (
        PF.render_compact(json.loads(v["content"]), PF.MAX_TOTAL_CHARS, ST.LEARNED_SECTIONS) if v else ""
    )
    corrections = [
        {
            "id": int(r["correction_id"]),
            "kind": r["kind"],
            "note": r["note"],
            "draft_excerpt": r["draft_excerpt"],
        }
        for r in c.execute(
            "SELECT * FROM profile_correction WHERE person=? AND used_at IS NULL"
            " ORDER BY correction_id LIMIT ?",
            (person, ST.MAX_CORRECTIONS),
        )
    ]
    conns = {
        r["connector"]: r["state"]
        for r in c.execute("SELECT connector, state FROM engine_connector WHERE scope=?", (job["scope"],))
    }
    return {
        "mode": "style",
        "job_id": job["job_id"],
        "run_id": et["run_id"],
        "person": person,
        "since": None if first else int(st["last_sent_at"]),
        "backfill_days": cfg["backfill_days"],
        "limit": cfg["backfill_limit"] if first else cfg["limit"],
        # task 0077: the policy (setting > job config > env > default Opus, design 8A.2)
        "model": lease_model(c, "profile_learn", person, job["scope"], job=json.loads(job["config"] or "{}")),
        "timeout_s": cfg["timeout_s"],
        "profile": profile_text,
        "corrections": corrections,
        "connectors": conns,
        "budget": B.model_allowed(c, job["owner"], now),
        "caller": job["caller"],
        "scope": job["scope"],
    }


class ProfileLearn:
    def __init__(self, coordinator, email_path):
        self.co = coordinator
        self.email = email_path
        self.db = coordinator.db
        self.store = EngineStore(self.db)
        self.profiles = PF.ProfileStore(self.db)

    def fire(self, job, run_id: int) -> int | None:
        busy = self.db.one(
            "SELECT e.task_id FROM engine_task e JOIN task t ON t.task_id = e.task_id"
            f" WHERE e.job_id=? AND e.mode='watch' AND t.status IN ({','.join('?' * len(OPEN_TASK_STATES))})",
            (job["job_id"], *OPEN_TASK_STATES),
        )
        if busy is not None:
            self.store.finish_run(run_id, True, f"previous run (task {busy[0]}) still open")
            return None
        conv = self.email._conversation()
        tid = self.email._task(conv, {"engine": "style", "job_id": job["job_id"], "run_id": run_id})
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO engine_task (task_id, caller, scope, owner, mode, job_id, run_id, created_at)"
                " VALUES (?,?,?,?, 'watch', ?, ?, ?)",
                (tid, job["caller"], job["scope"], job["owner"], job["job_id"], run_id, self.db.now()),
            )
        return tid

    def record(self, et, agent_id: str, ok: bool, rep: dict, error: str | None) -> None:
        """Inside EmailPath.on_complete's savepoint."""
        job = self.store.job(et["job_id"])
        if job is None:
            return
        run_id = et["run_id"]
        if rep.get("mode") == "closed":
            if run_id is not None:
                self.store.finish_run(run_id, True, f"not run: {rep.get('decision') or 'closed'}"[:200])
            return
        who = dict(caller=job["caller"], scope=job["scope"], owner=job["owner"])
        person = str(rep.get("person") or job["owner"])
        if person != job["owner"]:  # the report names the job's person or nobody
            person = job["owner"]
        sessions = rep.get("sessions") if isinstance(rep.get("sessions"), int) else 0
        if sessions > 0:  # decision 11: the learning run counts against the daily engine budget
            B.record(
                self.db,
                **who,
                kind="profile_learn",
                job_id=job["job_id"],
                run_id=run_id,
                task_id=et["task_id"],
                cost=rep.get("cost_usd"),
                model=rep.get("model"),  # task 0077
            )
        for name, st in (rep.get("connectors") or {}).items():
            if isinstance(st, dict) and st.get("state") == "failing":
                self.email.connector_failing(str(name)[:60], job["scope"], str(st.get("reason") or "")[:300])
        retry = str(rep.get("retry") or "")
        if retry:
            if run_id is not None:
                self.store.finish_run(run_id, True, f"waiting: {retry}"[:200])
            return
        made, refused = [], 0
        if ok:
            for p in rep.get("proposals") or []:
                if not isinstance(p, dict):
                    continue
                try:
                    if p.get("section") not in ST.LEARNED_SECTIONS:  # identity is never learned
                        raise PF.ProfileError("section not learnable")
                    pid, _note = self.profiles.propose(
                        person,
                        str(p.get("op") or ""),
                        str(p.get("section") or ""),
                        str(p.get("text") or ""),
                        str(p.get("old_text") or ""),
                        reason=str(p.get("reason") or ""),
                        source="correction" if p.get("basis") == "correction" else "sent_mail",
                        support=int(p.get("support") or 0) if isinstance(p.get("support"), int) else 0,
                        created_by=f"job:{job['job_id']}",
                        task_id=et["task_id"],
                    )
                except (PF.ProfileError, ValueError, TypeError):
                    refused += 1
                    continue
                if pid is not None and _note == "proposed":
                    made.append(pid)
            used = [i for i in rep.get("corrections_used") or [] if isinstance(i, int)]
            newest = rep.get("newest") if isinstance(rep.get("newest"), int) else None
            analysed = rep.get("analysed") if isinstance(rep.get("analysed"), int) else 0
            with self.db.tx() as c:
                if used:
                    c.execute(
                        "UPDATE profile_correction SET used_at=?, used_task_id=? WHERE person=?"
                        " AND used_at IS NULL"
                        f" AND correction_id IN ({','.join('?' * len(used))})",
                        (self.db.now(), et["task_id"], person, *used),
                    )
                c.execute(
                    "INSERT INTO profile_learn_state"
                    " (person, last_sent_at, last_run_at, analysed, updated_at)"
                    " VALUES (?,?,?,?,?) ON CONFLICT (person) DO UPDATE SET"
                    " last_sent_at=MAX(COALESCE(last_sent_at, 0), COALESCE(excluded.last_sent_at, 0)),"
                    " last_run_at=excluded.last_run_at, analysed=analysed + excluded.analysed,"
                    " updated_at=excluded.updated_at",
                    (
                        person,
                        # no sent mail found: everything before now is covered (no second backfill)
                        newest if newest is not None else int(self.db.clock().timestamp()),
                        self.db.now(),
                        analysed,
                        self.db.now(),
                    ),
                )
            self.db.audit(
                f"job:{job['job_id']}",
                "profile.learn",
                "ok",
                entity=f"profile:{person}",
                metadata={
                    "analysed": analysed,
                    "candidates": rep.get("candidates"),
                    "sessions": sessions,
                    "proposed": len(made),
                    "refused": refused,
                    "corrections_used": len(used),
                    "cost_usd": rep.get("cost_usd"),
                },
            )
        if run_id is not None:
            self.store.finish_run(run_id, ok, None if ok else (error or "learning run failed")[:300])
        if made and not M.quiet_hours(self.db.clock(), self._tz()):
            n = len(made)
            self.email._say(
                et["task_id"],
                f"Profile: {n} proposed change{'s' if n != 1 else ''} learned from your sent mail"
                f"{' and corrections' if rep.get('corrections_used') else ''}. Nothing changes until you "
                "approve. They come with the Sunday review, or /profile proposals shows them now.",
            )

    def _tz(self) -> str:
        from agent_harbor.engine.jobs import local_tz_name

        return getattr(self.co.cfg, "matters_tz", "") or local_tz_name()
