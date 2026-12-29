"""Coordinator side of web jobs: the web watcher and scheduled page extractions such as the
Thursday school job (the design notes, 1.3, 2.3-2.5, 7.4; the design notes).

DB work only (CLAUDE.md Rule 1: no process, no model, no network here). The fetch, the diff, the
PDF downloads, the restricted triage and the executor run on the mini worker
(`agent_harbor.worker.engine_web`).

- `watch_handler` / `run_handler`: the scheduler's handlers. A `watch` job with source `web`, or a
  `run` job with source `web`, becomes one engine task (chat kind, required_capability
  `engine_web`, target the mini worker), unless the previous run of the job is still open. A
  `watch` job with any other source goes to the email path, as before. A `run` job without a web
  page has no runner yet: its run fails with that reason (3 in a row: `failing`, in the digest).
- `web_lease`: the lease's `engine` field for such a task (from the tables, never from model
  text): the page settings, the cursor (hash, snapshot, HTTP validators), PDFs already handed
  off, connector states, action keys already recorded, the calendar policy and today's budget.
- `WebPath.record`: the worker's report: `web_check` row, cursor, new PDFs, model usage, every
  proposal and decision in `engine_action` (rejected = injection alarm, PA 5.3), matters, asks,
  failing connectors (incident, no retry: PA 6.3), a login site parks the job (PA 7.4 step 4),
  and ONE brief message in the Matters topic, held for the digest during quiet hours (decision
  7, the same `quiet_hours` W13 uses for its cards).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime

from agent_harbor.awareness.models import lease_model  # task 0077
from agent_harbor.db.repository import iso
from agent_harbor.engine import budget as B
from agent_harbor.engine import executor as X
from agent_harbor.engine import jobs as J
from agent_harbor.engine import matters as M
from agent_harbor.engine import web as W
from agent_harbor.engine.store import EngineStore
from agent_harbor.engine.triage_brief import record_if_used, web_watch_awareness  # task 0086 (A5)

log = logging.getLogger("agent_harbor.engine.web_path")

ENGINE_WEB = "engine_web"  # what the mini worker advertises (worker/engine_web.capable)
MINI = "mini-worker"
OPEN_TASK_STATES = ("queued", "assigned", "running", "reconciling", "waiting_for_approval", "blocked")
OUTCOMES = ("unchanged", "changed", "first", "baseline", "deferred", "needs_login", "blocked", "error")
FAILED_OUTCOMES = ("blocked", "error")  # count toward `failing` (3 in a row)
KNOWN_IN_LEASE = 500
DOCS_IN_LEASE = 500
FILES_CALLER = "pilot"  # the personal bot's harbor-files caller (OPERATIONS 20, 21.2)
FILES_SCOPE = "personal"


def is_web(job) -> bool:
    try:
        return json.loads(job["config"] or "{}").get("source") == "web"
    except (TypeError, ValueError):
        return False


# ---- lease (inside Database.lease_next's transaction) ----------------------------------------------


def web_lease(c: sqlite3.Connection, et, job, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    if job["status"] not in ("active", "failing"):
        return {
            "mode": "closed",
            "job_id": et["job_id"],
            "run_id": et["run_id"],
            "decision": "job not active",
        }
    try:
        cfg = W.check_config(json.loads(job["config"] or "{}"), job["kind"])
    except ValueError as e:
        return {"mode": "closed", "job_id": et["job_id"], "run_id": et["run_id"], "decision": str(e)[:200]}
    cur = c.execute("SELECT * FROM watch_cursor WHERE job_id=?", (job["job_id"],)).fetchone()
    cursor = None
    if cur is not None and cur["page_hash"]:
        cursor = {
            "page_hash": cur["page_hash"],
            "snapshot_path": cur["snapshot_path"],
            "etag": cur["page_etag"],
            "last_modified": cur["page_last_modified"],
        }
    docs = c.execute(
        "SELECT sha256, url FROM web_document WHERE job_id=? ORDER BY doc_id DESC LIMIT ?",
        (job["job_id"], DOCS_IN_LEASE),
    ).fetchall()
    conns = {
        r["connector"]: r["state"]
        for r in c.execute("SELECT connector, state FROM engine_connector WHERE scope=?", (job["scope"],))
    }
    known = {
        r["idempotency_key"]: r["state"]
        for r in c.execute(
            "SELECT idempotency_key, state FROM engine_action WHERE scope=? AND state IN"
            " ('done','failed','outcome_unknown','rejected') ORDER BY action_id DESC LIMIT ?",
            (job["scope"], KNOWN_IN_LEASE),
        )
    }
    return {
        "mode": "web",
        "job_id": job["job_id"],
        "run_id": et["run_id"],
        "kind": job["kind"],
        "title": job["title"],
        "brief": (cfg.get("brief") or job["brief"] or "")[:2000],
        "config": cfg,
        "first_run": W.first_run_mode(cfg, job["kind"]),
        "cursor": cursor,
        "known_docs": sorted({r["sha256"] for r in docs}),
        "seen_urls": sorted({r["url"] for r in docs})[:DOCS_IN_LEASE],
        "connectors": conns,
        "known": known,
        "policy": {
            "calendar_writes": cfg.get("calendar_writes", True) is not False,
            # today's writes per role (informational since task 0143b removed the daily caps)
            "writes_today": B.writes_today(c, job["scope"], now),
        },
        "budget": B.model_allowed(c, job["owner"], now),
        # task 0077: the triage model from the policy (setting > job config > env > default)
        "model": lease_model(c, "triage_web", job["owner"], job["scope"], job=cfg),
        "preferences": list(cfg.get("preferences") or []),
        "files": {
            "caller": FILES_CALLER,
            "scope": FILES_SCOPE,
            "category": cfg.get("category") or "",
            "matter_id": job["matter_id"],
        },
        "caller": job["caller"],
        "scope": job["scope"],
        # task 0086 (A5): a watcher's prompt gets brief.for_web before the fence; a `run` step
        # gets the run variant from db/repository.py (brief.run_brief, recorded at the lease)
        **(
            {"awareness": aw}
            if job["kind"] == "watch" and (aw := web_watch_awareness(c, job, cfg.get("brief") or "", now))
            else {}
        ),
    }


# ---- digest (registered in W13's build_digest) -------------------------------------------------------


def digest_section(
    db, scope: str, now: datetime, tz: str, since: datetime
) -> list[tuple[str, list[str], bool]]:
    """'Web checks': per job since the last digest, unchanged checks (PA 7.4: "one line in the
    digest, no model cost"), changes not told yet (quiet hours), a login site, failed checks."""
    rows = db.query(
        "SELECT w.*, j.title AS job_title FROM web_check w JOIN job j ON j.job_id = w.job_id"
        " WHERE w.scope=? AND w.checked_at > ? ORDER BY w.checked_at",
        (scope, iso(since.astimezone(UTC))),
    )
    per_job: dict[int, dict] = {}
    for r in rows:
        d = per_job.setdefault(r["job_id"], {"title": r["job_title"], "unchanged": 0, "lines": []})
        o = r["outcome"]
        name = f"job {r['job_id']} {d['title'][:60]}"
        if o in ("unchanged", "baseline"):
            d["unchanged"] += 1
        elif o in ("changed", "first") and not r["told"]:
            d["lines"].append(f"- {name} changed: {(r['summary'] or 'see the page')[:200]}")
        elif o == "deferred":
            d["lines"].append(f"- {name} changed; read on a later check (engine budget or memory)")
        elif o == "needs_login":
            d["lines"].append(f"- {name}: the site needs a login; job paused (logins are phase 4)")
        elif o in FAILED_OUTCOMES:
            d["lines"].append(f"- {name}: check failed ({(r['error'] or o)[:120]})")
    lines: list[str] = []
    for d in per_job.values():
        if d["unchanged"]:
            n = d["unchanged"]
            lines.append(f"- {d['title'][:60]}: no change" + (f" ({n} checks)" if n > 1 else ""))
        lines.extend(d["lines"])
    return [("Web checks", lines, True)] if lines else []


def _register_digest() -> None:
    from agent_harbor import safety_limits  # task 0144: one plain line per safety limit that held

    for fn in (digest_section, B.digest_section, safety_limits.digest_section):
        if fn not in M.DIGEST_EXTRAS:
            M.DIGEST_EXTRAS.append(fn)


_register_digest()


# ---- the desk ---------------------------------------------------------------------------------------


class WebPath:
    def __init__(self, coordinator, email):
        self.co = coordinator
        self.db = coordinator.db
        self.email = email  # the email path: conversation, tasks, asks, connectors, incidents
        self.store = EngineStore(self.db)

    @property
    def matters(self):
        return self.co.matters_port  # W13's matters through the shared adapter (task 0050)

    def tz(self) -> str:
        return getattr(self.co.cfg, "matters_tz", "") or J.local_tz_name()

    # -- scheduler handlers (inside the tick's transaction) --

    def watch_handler(self, job, run_id: int) -> int | None:
        if is_web(job):
            return self._fire(job, run_id)
        return self.email.watch_handler(job, run_id)

    def run_handler(self, job, run_id: int) -> int | None:
        if is_web(job):
            return self._fire(job, run_id)
        from agent_harbor.engine import profile_path

        if profile_path.is_style(job) and getattr(self.co, "profile_learn", None) is not None:
            return self.co.profile_learn.fire(job, run_id)  # task 0070: profile learning run
        from agent_harbor.awareness import data_map

        if data_map.is_data_map(job):  # task 0082 (A2b): map of lists and calendars
            return data_map.fire(self.co, job, run_id)
        raise ValueError("this run job has no page to read; only web extractions have a runner yet")

    def _fire(self, job, run_id: int) -> int | None:
        W.check_config(json.loads(job["config"] or "{}"), job["kind"])  # ValueError fails the run
        busy = self.db.one(
            "SELECT e.task_id FROM engine_task e JOIN task t ON t.task_id = e.task_id"
            f" WHERE e.job_id=? AND e.mode='watch' AND t.status IN ({','.join('?' * len(OPEN_TASK_STATES))})",
            (job["job_id"], *OPEN_TASK_STATES),
        )
        if busy is not None:
            self.store.finish_run(run_id, True, f"previous run (task {busy[0]}) still open")
            return None
        conv = self.email._conversation()
        tid = self.email._task(
            conv, {"engine": "web", "job_id": job["job_id"], "run_id": run_id}, capability=ENGINE_WEB
        )
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO engine_task (task_id, caller, scope, owner, mode, job_id, run_id, created_at)"
                " VALUES (?,?,?,?, 'watch', ?, ?, ?)",
                (tid, job["caller"], job["scope"], job["owner"], job["job_id"], run_id, self.db.now()),
            )
        return tid

    # -- completion (inside EmailPath.on_complete's savepoint) --

    def record(self, et, agent_id: str, ok: bool, rep: dict, error: str | None) -> None:
        job = self.store.job(et["job_id"])
        if job is None:
            return
        who = dict(caller=job["caller"], scope=job["scope"], owner=job["owner"])
        if rep.get("mode") == "closed":
            # the job was paused or cancelled after the run fired: nothing was fetched
            if et["run_id"] is not None:
                self.store.finish_run(et["run_id"], True, "job not active when the run started")
            return
        outcome = rep.get("outcome") if rep.get("outcome") in OUTCOMES else "error"
        now = self.db.clock()
        quiet = M.quiet_hours(now, self.tz())
        # 1. model usage (decision 11)
        tri = rep.get("triage") if isinstance(rep.get("triage"), dict) else {}
        if B.is_model_run(tri):
            B.record(
                self.db,
                **who,
                kind="triage_web",
                job_id=job["job_id"],
                run_id=et["run_id"],
                task_id=et["task_id"],
                cost=tri.get("cost_usd"),
                model=tri.get("model"),  # task 0077
            )
            if job["kind"] == "watch":  # task 0086 (A5): the for_web brief this run really used
                try:
                    cfg_brief = str(json.loads(job["config"] or "{}").get("brief") or "")
                except ValueError:
                    cfg_brief = ""
                with self.db.tx() as c:
                    record_if_used(c, "web", job, et["task_id"], agent_id, tri, cfg_brief, now=now)
        # 2. cursor (only when the worker says the page version was taken in)
        cur = rep.get("cursor")
        if isinstance(cur, dict) and isinstance(cur.get("page_hash"), str):
            self._set_cursor(job, cur)
        # 3. PDFs handed to the file pipeline
        ndocs = self._documents(job, et["run_id"], rep.get("documents"))
        # 4. connectors that lost access (incident once, no retry)
        for name, st in (rep.get("connectors") or {}).items():
            if isinstance(st, dict) and st.get("state") == "failing":
                self.email.connector_failing(str(name)[:60], job["scope"], str(st.get("reason") or "")[:300])
        # 5. proposals and decisions
        effects = {e.get("key"): e for e in rep.get("effects") or [] if isinstance(e, dict)}
        page_url = str(
            (rep.get("page") or {}).get("url") or json.loads(job["config"] or "{}").get("url") or ""
        )
        counts: dict[str, int] = {}
        # triage's relevance for the page: the coordinator re-checks the consistency rule too
        tri_items = tri.get("items") if isinstance(tri.get("items"), list) else []
        page_rel = next((i.get("relevance") for i in tri_items if isinstance(i, dict)), None)
        for n, d in enumerate(rep.get("decisions") or []):
            if isinstance(d, dict):
                self._record_decision(et, job, who, n, d, effects, page_url, counts, agent_id, page_rel)
        # 6. a login site parks the job (PA 7.4 step 4)
        if outcome == "needs_login" and job["status"] in ("active", "failing"):
            self.store.set_status(job["job_id"], "paused", "engine")
        # 7. the check row, the run, the brief message
        items = tri.get("items") if isinstance(tri.get("items"), list) else []
        summary = next((str(i.get("summary") or "") for i in items if isinstance(i, dict)), "")[:300]
        relevance = next((i.get("relevance") for i in items if isinstance(i, dict)), None)
        page = rep.get("page") if isinstance(rep.get("page"), dict) else {}
        text = self._brief(job, outcome, summary, relevance, counts, ndocs, rep)
        told = bool(text) and not quiet
        with self.db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO web_check (run_id, caller, scope, owner, job_id, task_id, outcome,"
                " page_hash, title, http_status, documents, summary, told, error, checked_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    et["run_id"],
                    job["caller"],
                    job["scope"],
                    job["owner"],
                    job["job_id"],
                    et["task_id"],
                    outcome,
                    (cur or {}).get("page_hash") if isinstance(cur, dict) else None,
                    str(page.get("title") or "")[:200] or None,
                    page.get("status") if isinstance(page.get("status"), int) else None,
                    ndocs,
                    summary or None,
                    int(told),
                    (str(rep.get("note") or error or "")[:300] or None)
                    if outcome in FAILED_OUTCOMES
                    else None,
                    self.db.now(),
                ),
            )
        if et["run_id"] is not None:
            good = ok and outcome not in FAILED_OUTCOMES
            self.store.finish_run(et["run_id"], good, None if good else (rep.get("note") or error or outcome))
        if told:
            self.email._say(et["task_id"], text)

    def _set_cursor(self, job, cur: dict) -> None:
        def s(v, n=300):
            return str(v)[:n] if isinstance(v, str) and v else None

        with self.db.tx() as c:
            c.execute(
                "INSERT INTO watch_cursor (job_id, caller, scope, owner, source, page_hash, snapshot_path,"
                " page_etag, page_last_modified, page_fetched_at, updated_at)"
                " VALUES (?,?,?,?, 'web', ?,?,?,?,?,?) ON CONFLICT (job_id) DO UPDATE SET"
                " source='web', page_hash=excluded.page_hash, snapshot_path=excluded.snapshot_path,"
                " page_etag=excluded.page_etag, page_last_modified=excluded.page_last_modified,"
                " page_fetched_at=excluded.page_fetched_at, updated_at=excluded.updated_at",
                (
                    job["job_id"],
                    job["caller"],
                    job["scope"],
                    job["owner"],
                    s(cur.get("page_hash"), 64),
                    s(cur.get("snapshot_path"), 500),
                    s(cur.get("etag")),
                    s(cur.get("last_modified")),
                    self.db.now(),
                    self.db.now(),
                ),
            )

    def _documents(self, job, run_id, docs) -> int:
        n = 0
        for d in docs if isinstance(docs, list) else []:
            if not isinstance(d, dict):
                continue
            sha, url = d.get("sha256"), d.get("url")
            if not (isinstance(sha, str) and len(sha) == 64 and isinstance(url, str) and url):
                continue
            with self.db.tx() as c:
                cur = c.execute(
                    "INSERT OR IGNORE INTO web_document (caller, scope, owner, job_id, url, sha256, size,"
                    " name, handoff_id, run_id, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job["caller"],
                        job["scope"],
                        job["owner"],
                        job["job_id"],
                        url[:2000],
                        sha,
                        d.get("size") if isinstance(d.get("size"), int) else None,
                        str(d.get("name") or "")[:200] or None,
                        str(d.get("handoff_id") or "")[:80] or None,
                        run_id,
                        self.db.now(),
                    ),
                )
                if cur.rowcount == 1 and d.get("handoff_id"):
                    n += 1
        return n

    def _record_decision(
        self, et, job, who, n, d, effects, page_url, counts, agent_id, relevance=None
    ) -> None:
        typ = str(d.get("type") or "?")[:40]
        level = str(d.get("level") or "reject")
        iid = d.get("message_id") if isinstance(d.get("message_id"), str) else None
        # Do not trust the worker's level: outside the allowlist, or above the type's policy, or a
        # reply on a web page (no sender) is recorded as rejected.
        if level != "reject" and (
            level not in X.allowed_levels(typ) or typ in ("draft_reply", "send_reply")
        ):
            level, d = "reject", {**d, "reason": f"level {level!r} not allowed for {typ} on a web page"}
        if level != "reject" and (typ == "matter_open" or level == "ask"):
            # Consistency (as in email_path): the coordinator itself opens matters and asks, so a
            # worker on older code cannot slip one through for a page triage called "ignore".
            why = X.relevance_conflict(typ, relevance)
            if why:
                level, d = "reject", {**d, "reason": why}
        payload = d.get("payload") if isinstance(d.get("payload"), dict) and level != "reject" else None
        if payload is None:
            payload = {
                "item": iid,
                "type": typ,
                "reason": str(d.get("reason") or "")[:300],
                "run": et["run_id"],
                "n": n,
            }
            target = "rejected"
        else:
            target = str(d.get("target") or "")[:300]
        aid, created = self.store.propose_action(
            **who,
            origin=f"item:{iid}" if iid else f"job:{job['job_id']}",
            type_=typ,
            target=target,
            payload=payload,
        )
        state, result, matter_id = None, None, None
        eff = effects.get(d.get("key")) if level in ("silent", "tell") else None
        if level == "reject":
            state = "rejected"
            self.db.audit(
                "engine",
                "engine.rejected",
                "rejected",
                entity=f"engine_action:{aid}",
                metadata={"type": typ, "reason": str(d.get("reason") or "")[:200], "item": (iid or "")[:120]},
            )
            counts["rejected"] = counts.get("rejected", 0) + 1
        elif level == "defer":
            state = "proposed"
            if str(d.get("reason") or "").startswith("safety limit"):  # task 0144: in the digest
                counts["safety_held"] = counts.get("safety_held", 0) + 1
            else:
                counts[f"deferred_{typ}"] = counts.get(f"deferred_{typ}", 0) + 1
        elif typ == "ignore":
            state = "done"
        elif typ == "matter_open":
            matter_id = self._open_matter(job, who, aid, created, payload, page_url, iid)
            state = "done" if matter_id is not None else "proposed"
            if matter_id is not None and created:
                counts["matters"] = counts.get("matters", 0) + 1
        elif level == "ask":
            if created:
                meta = {"sender_name": W.host_of(page_url) or "a web page", "subject": job["title"]}
                self.email._open_ask(et, job, aid, typ, payload, meta, agent_id, capability=ENGINE_WEB)
            return
        elif eff is not None and eff.get("state") in ("done", "failed", "outcome_unknown", "rejected"):
            state = eff["state"]
            result = json.dumps(
                {k: eff.get(k) for k in ("code", "error", "upsert", "owner") if eff.get(k) is not None}
            )
            if eff.get("connector"):
                self.email.connector_failing(
                    eff["connector"], job["scope"], str(eff.get("error") or "not_authorized")
                )
            if state == "done" and created:
                counts[typ] = counts.get(typ, 0) + 1
        matter_id = matter_id or job["matter_id"]
        with self.db.tx() as c:
            c.execute(
                "UPDATE engine_action SET decision=?, reason=?, state=COALESCE(?, state),"
                " external_id=COALESCE(?, external_id), result=COALESCE(?, result), job_run_id=?,"
                " task_id=?, matter_id=COALESCE(?, matter_id), updated_at=? WHERE action_id=?",
                (
                    level,
                    str(d.get("reason") or "")[:300],
                    state,
                    (eff or {}).get("external_id"),
                    result,
                    et["run_id"],
                    et["task_id"],
                    matter_id,
                    self.db.now(),
                    aid,
                ),
            )
        if level == "tell" and typ in X.WRITE_TYPES and created and (eff or {}).get("state") == "done":
            about = f"{W.host_of(page_url) or 'a web page'}: {str(job['title'] or '')[:100]}"
            self.email.tell_write(et["task_id"], aid, typ, payload, about)  # family write: [Undo]
        # an event or reminder made for a job that belongs to a matter is linked to it
        if (
            job["matter_id"] is not None
            and eff is not None
            and eff.get("state") == "done"
            and eff.get("external_id")
            and typ in ("reminder", "calendar_event")
        ):
            try:
                self.matters.link(
                    job["matter_id"],
                    "reminder" if typ == "reminder" else "event",
                    str(eff["external_id"]),
                    payload.get("title", ""),
                    f"engine_action:{aid}",
                )
            except Exception:  # noqa: BLE001 - the matter may be gone; the action row keeps it
                log.warning("web path: could not link action %s to matter %s", aid, job["matter_id"])

    def _open_matter(self, job, who, aid, created, payload, page_url, iid) -> int | None:
        """One matter per proposal, once: a retried recording finds it through its action row."""
        if not created:
            row = self.db.one("SELECT matter_id FROM engine_action WHERE action_id=?", (aid,))
            if row is not None and row["matter_id"] is not None:
                return int(row["matter_id"])
        nad = payload.get("next_action_date")
        due = payload.get("due_date")
        try:
            mid = self.matters.open(
                caller=who["caller"],
                scope=who["scope"],
                owner=who["owner"],
                actor="engine",
                origin=f"item:{iid}"[:120] if iid else f"job:{job['job_id']}",
                title=str(payload.get("title") or "")[:200] or job["title"][:200],
                kind=str(payload.get("kind") or "")[:40],
                summary=f"From {job['title'][:80]} ({W.host_of(page_url)})"[:300],
                next_action=str(payload.get("next_action") or "")[:300],
                next_action_at=f"{nad}T09:00:00" if nad else None,
                due_at=f"{due}T23:59:00" if due else None,
                priority=str(payload.get("priority") or "normal"),
                creator=who["caller"],
            )
        except (ValueError, LookupError) as e:
            log.warning("web path: matter for action %s not opened: %s", aid, e)
            return None
        if page_url:
            try:
                self.matters.link(mid, "url", page_url[:500], job["title"][:200], f"engine_action:{aid}")
            except Exception:  # noqa: BLE001
                log.warning("web path: could not link the page to matter %s", mid)
        return mid

    def _brief(self, job, outcome, summary, relevance, counts, ndocs, rep) -> str:
        """The one brief message in Matters (PA 7.4 step 3), or "" when there is nothing to say."""
        name = f"{job['title'][:80]} (job {job['job_id']})"
        if outcome == "needs_login":
            return (
                f"{name}: the site needs a login. I paused the job; login sites come with phase 4 "
                "(or give me a page that needs no login)."
            )
        if outcome not in ("changed", "first"):
            return ""
        done = []
        if counts.get("calendar_event"):
            done.append(f"{counts['calendar_event']} event(s) in your calendar")
        if counts.get("reminder"):
            done.append(f"{counts['reminder']} reminder(s)")
        if counts.get("matters"):
            done.append(f"{counts['matters']} new matter(s)")
        if ndocs:
            done.append(f"{ndocs} PDF(s) sent to the file pipeline")
        waiting = counts.get("deferred_calendar_event", 0) + counts.get("deferred_reminder", 0)
        if not done and not waiting and relevance in (None, "ignore"):
            return ""  # nothing worth a message: the digest line is enough
        head = f"{name} {'first reading' if outcome == 'first' else 'changed'}"
        text = f"{head}: {summary}" if summary else head
        if done:
            text += ". Done: " + ", ".join(done)
        if waiting:
            text += (
                f". {waiting} event(s)/reminder(s) not written: Shelly's calendar and Reminders writes "
                "are off until the permissions session"
            )
        return text[:1200] + "."
