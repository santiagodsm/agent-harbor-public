"""Coordinator side of the email path (the design notes, 4, 5, 7.3; OPERATIONS 25).

DB work only (CLAUDE.md Rule 1: no process, no model, no network here):

- `watch_handler`: the scheduler's handler for `watch` jobs with source `mail`. It creates one
  engine task (chat kind, required_capability 'engine_email', target the mini worker) per run,
  unless the previous run of the same job is still open.
- `engine_lease`: called from Database.lease_next inside its transaction. It builds the lease's
  `engine` field from the tables (job config, cursor, seen ids, connector states, approvals). A
  task with the capability but no engine row is cancelled, never run as a chat.
- `EmailPath.on_complete`: records the worker's report: seen items and their metadata (never a
  body, decision 13), the cursor, every proposal and decision in `engine_action` (the audit trail
  of PA 5.3, rejected ones are the injection alarm), matters through the port
  (engine/email_matters.py), Ask-the owner approvals for risky actions, incidents for connectors
  that lost access (and the connector goes `failing`: nothing retries it).
- Approvals: every `send_reply` (risky item 1) becomes its own small task parked on an Ask
  approval (AskDesk.park: hash-bound buttons, single use, expiry). The `harbor_mac_approval` view
  (migration 0019) derives 'approved' from that Ask row only, which is what `harbor-mac mail send`
  checks. Approve re-queues the task; its lease carries the exact message and the approval id.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from datetime import UTC, datetime

from agent_harbor import (
    incidents,
    mail_actions,  # task 0103 (X1): blocked-sender lease filter
    messages_watch,  # task 0106 (M1): coordinator side only (no chat.db)
)
from agent_harbor.awareness import calendar as awareness_calendar  # task 0084 (A8)
from agent_harbor.awareness import data_map as _data_map  # task 0082 (A2b)
from agent_harbor.awareness import trackers as _trackers  # task 0088 (A9)
from agent_harbor.awareness.models import lease_model  # task 0077
from agent_harbor.db.repository import parse_iso
from agent_harbor.engine import budget, profile_path, triage_brief, web_path
from agent_harbor.engine import executor as X
from agent_harbor.engine.email_matters import MatterPort, MatterSpec
from agent_harbor.engine.matters_adapter import MattersAdapter
from agent_harbor.engine.store import EngineStore

log = logging.getLogger("agent_harbor.engine.email_path")
# connectors.mail_store.SHELLY, copied: importing mail_store would pull subprocess code into the
# coordinator (CLAUDE.md Rule 1, tests/test_phase1_rule1.py).
MS_SHELLY = "Shelly"

ENGINE_CAPABILITY = "engine_email"  # what the mini worker advertises once the setup session enabled mail

MINI = "mini-worker"  # engine tasks run on the mini only (PA 2.1)
SEEN_IN_LEASE = 3000
KNOWN_IN_LEASE = 500
OPEN_TASK_STATES = ("queued", "assigned", "running", "reconciling", "waiting_for_approval", "blocked")
TOPIC_KEYS = ("matters", "mac_mini")  # Matters topic (W13) when it exists, else Shelly's topic
STATE_OF_EFFECT = {
    "done": "done",
    "failed": "failed",
    "outcome_unknown": "outcome_unknown",
    "rejected": "rejected",
}
INCIDENT_SERVICE = {"mail_store": "harbor_engine_mail"}  # harbor_mac:* -> "harbor_mac"


def _service(connector: str) -> str:
    return INCIDENT_SERVICE.get(
        connector, "harbor_mac" if connector.startswith("harbor_mac") else "harbor_engine"
    )


# ---- lease (inside Database.lease_next's transaction) ------------------------------------------------


def engine_lease(c: sqlite3.Connection, task_row, now=None) -> dict | None:
    """The lease's `engine` field for a task with ENGINE_CAPABILITY (or W20's engine_web), or None
    (no engine row: the caller cancels the task). `now`: the repository's clock (budget day)."""
    et = c.execute("SELECT * FROM engine_task WHERE task_id=?", (task_row["task_id"],)).fetchone()
    if et is None or et["state"] != "open":
        return None
    if et["mode"] == "watch":
        return _watch_lease(c, et, now)
    if et["mode"] == "undo":
        return _undo_lease(c, et)
    if et["mode"] == "send":
        a = c.execute("SELECT * FROM engine_action WHERE action_id=?", (et["action_id"],)).fetchone()
        ap = c.execute(
            "SELECT decision, used_at, expires_at FROM harbor_mac_approval WHERE approval_id=?",
            (et["approval_id"],),
        ).fetchone()
        if a is None or ap is None:
            return {"mode": "closed", "action_id": et["action_id"], "decision": "missing"}
        if ap["decision"] != "approved" or ap["used_at"] is not None:
            return {"mode": "closed", "action_id": et["action_id"], "decision": ap["decision"]}
        payload = json.loads(a["payload"])
        message = {k: payload.get(k) for k in ("to", "cc", "bcc", "subject", "body", "from")}
        return {
            "mode": "send",
            "action_id": a["action_id"],
            "approval_id": et["approval_id"],
            "key": a["idempotency_key"],
            "message": message,
        }
    return {"mode": "answer", "action_id": et["action_id"]}


def _undo_lease(c, et) -> dict:
    """[Undo] of a family write: what the worker removes (only Shelly's own item, by its URL)."""
    if et["action_id"] is None:  # task 0132 (WP3): a [Merge] of duplicates (calendar_dedup)
        from agent_harbor import calendar_dedup as CD

        lease = CD.merge_lease(c, et)
        return lease or {"mode": "closed", "action_id": None, "decision": "missing"}
    a = c.execute("SELECT * FROM engine_action WHERE action_id=?", (et["action_id"],)).fetchone()
    if a is None or a["type"] not in X.WRITE_TYPES:
        return {"mode": "closed", "action_id": et["action_id"], "decision": "missing"}
    payload = json.loads(a["payload"])
    return {
        "mode": "undo",
        "action_id": a["action_id"],
        "type": a["type"],
        "key": a["idempotency_key"],
        "target": X._target(payload),
        "external_id": a["external_id"],
    }


def _watch_lease(c, et, now=None) -> dict:
    job = c.execute("SELECT * FROM job WHERE job_id=?", (et["job_id"],)).fetchone()
    if job is not None and web_path.is_web(job):  # task 0054 (W20): web watchers and page runs
        return web_path.web_lease(c, et, job, now)
    if job is not None and profile_path.is_style(job):  # task 0070: profile learning run
        return profile_path.style_lease(c, et, job, now)
    if job is not None and _data_map.is_data_map(job):  # task 0082 (A2b): map of lists and calendars
        return _data_map.lease(c, et, job, now)
    if job is not None and awareness_calendar.is_calendar_job(job):  # task 0084 (A8): calendar/reminders
        return awareness_calendar.calendar_lease(c, et, job, now)
    if job is not None and _trackers.is_tracker_job(job):  # task 0088 (A9): a tracker refresh
        return _trackers.lease(c, et, job, now)
    if job is not None and messages_watch.is_messages_job(job):  # task 0106 (M1): text messages
        return messages_watch.lease(c, et, job, now)
    if job is None or job["status"] not in ("active", "failing"):
        return {
            "mode": "closed",
            "job_id": et["job_id"],
            "run_id": et["run_id"],
            "decision": "job not active",
        }
    cfg = json.loads(job["config"] or "{}")
    cur = c.execute("SELECT * FROM watch_cursor WHERE job_id=?", (job["job_id"],)).fetchone()
    cursor = None
    if cur is not None and cur["mail_rowid"] is not None:
        cursor = {
            "last_rowid": cur["mail_rowid"],
            "file_id": cur["store_file_id"],
            "since": cur["mail_since"],
        }
    seen = [
        r[0]
        for r in c.execute(
            "SELECT external_id FROM seen_item WHERE job_id=? ORDER BY item_id DESC LIMIT ?",
            (job["job_id"], SEEN_IN_LEASE),
        )
    ]
    # Task 0060: hand-off keys (shelly:<Message-ID>) always travel, even past the newest 3000, so
    # the probe's 30-day Shelly re-check never reports a hand-off twice.
    seen += [
        r[0]
        for r in c.execute(
            "SELECT external_id FROM seen_item WHERE job_id=? AND external_id LIKE 'shelly:%'"
            " ORDER BY item_id DESC LIMIT ?",
            (job["job_id"], SEEN_IN_LEASE),
        )
    ]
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
    rules = _rules_for_lease(c, job["scope"], cfg)  # W22: standing rules (engine domain)
    return {
        "mode": "watch",
        "job_id": job["job_id"],
        "run_id": et["run_id"],
        "source": "mail",
        # integration 0117 (fix f): queued mail actions the worker runs before the probe
        **mail_actions.lease_queue(c, job["owner"], job["scope"]),
        "config": {
            **{
                k: cfg.get(k)
                for k in ("accounts", "ignore_senders", "ignore_domains", "drop_noreply", "backfill")
                if k in cfg
            },
            # W22: the owner's ignore rules, applied by the probe (no key when there are none)
            **({"ignore_rules": rules["ignore_rules"]} if rules.get("ignore_rules") else {}),
            # task 0103 (X1): blocked senders (sender_block) are filtered by the probe before the model
            **mail_actions.lease_filter(c, job["owner"], job["scope"], cfg),
        },
        "cursor": cursor,
        "seen": seen,
        "connectors": conns,
        "known": known,
        # W20: on unless the job says false; the worker's engine-connectors.json switch decides last
        "policy": {
            "calendar_writes": cfg.get("calendar_writes", True) is not False,
            "writes_today": budget.writes_today(c, job["scope"], now),  # informational (task 0143b)
        },
        "budget": budget.model_allowed(c, job["owner"], now or datetime.now(UTC)),  # W20, decision 11
        # task 0077: the triage model from the policy (setting > job config > env > default)
        "model": lease_model(c, "triage_mail", job["owner"], job["scope"], job=cfg),
        # W22: preferences from the rule table win; the job's own config list is the fallback.
        # task 0086 (A5): listed through instructions.for_triage (migrated rules once), plus the
        # awareness brief and the tracker list for the triage prompt (before the fence)
        **triage_brief.mail_lease_parts(
            c,
            job,
            rules.get("preferences") or [str(p)[:200] for p in (cfg.get("preferences") or [])][:30],
            now,
        ),
        "caller": job["caller"],
        "scope": job["scope"],
        # task 0070: how the person writes, for triage's draft_reply / send_reply bodies
        **({"profile": ptext} if (ptext := _profile_for_lease(c, job)) else {}),
    }


def _profile_for_lease(c, job) -> str | None:
    from agent_harbor import profile as PF

    person = PF.person_of_scope(c, job["scope"]) or job["owner"]
    return PF.writing_text(c, person)


def _rules_for_lease(c, scope: str, cfg: dict) -> dict:
    """W22 (PA 4.4): `ignore` rules on sender / domain / subject go into the probe's config (it
    applies them with no model and reports 'rule <id>'); every other engine rule is added to the
    triage prompt's standing preferences. Reads the `rule` table with the lease's own connection
    (inside its transaction); on an older schema it adds nothing."""
    from agent_harbor.engine import rules as R

    try:
        rows = c.execute(
            "SELECT rule_id, condition, effect, plain FROM rule WHERE scope=? AND domain='engine'"
            " AND status='active' ORDER BY rule_id LIMIT 200",
            (scope,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    ignore, prefs = [], [str(p)[:200] for p in (cfg.get("preferences") or [])]
    for r in rows:
        try:
            cond, eff = json.loads(r["condition"]), json.loads(r["effect"])
        except ValueError:
            continue
        if R.deterministic(cond, eff):
            ignore.append({"id": int(r["rule_id"]), **cond})
        else:
            prefs.append(str(r["plain"])[:200])
    return {"ignore_rules": ignore[:100], "preferences": prefs[:30]}


# ---- the desk -----------------------------------------------------------------------------------------


class EmailPath:
    def __init__(self, coordinator, matters: MatterPort | None = None):
        self.co = coordinator
        self.db = coordinator.db
        self.store = EngineStore(self.db)
        self.matters: MatterPort = matters if matters is not None else MattersAdapter(self.db)

    # -- scheduler handler (inside the tick's transaction) --

    def watch_handler(self, job, run_id: int) -> int | None:
        cfg = json.loads(job["config"] or "{}")
        if cfg.get("source") != "mail":
            raise ValueError(f"no watcher for source {cfg.get('source')!r} yet")
        busy = self.db.one(
            "SELECT e.task_id FROM engine_task e JOIN task t ON t.task_id = e.task_id"
            f" WHERE e.job_id=? AND e.mode='watch' AND t.status IN ({','.join('?' * len(OPEN_TASK_STATES))})",
            (job["job_id"], *OPEN_TASK_STATES),
        )
        if busy is not None:
            # the previous run has not finished (worker busy or offline): never two at once
            self.store.finish_run(run_id, True, f"previous run (task {busy[0]}) still open")
            return None
        conv = self._conversation()
        tid = self._task(conv, {"engine": "watch", "job_id": job["job_id"], "run_id": run_id})
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO engine_task (task_id, caller, scope, owner, mode, job_id, run_id, created_at)"
                " VALUES (?,?,?,?, 'watch', ?, ?, ?)",
                (tid, job["caller"], job["scope"], job["owner"], job["job_id"], run_id, self.db.now()),
            )
        return tid

    def _conversation(self) -> int:
        chat = int(self.co.cfg.authorized_user_id)
        for key in TOPIC_KEYS:
            t = self.db.topic_by_key(chat, key)
            if t is not None:
                return int(
                    self.db.conversation_for(chat, t["message_thread_id"], key, t["name"], MINI)[
                        "conversation_id"
                    ]
                )
        return int(self.db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])

    def _task(self, conv_id: int, spec: dict, capability: str = ENGINE_CAPABILITY) -> int:
        """A task only a worker with ENGINE_CAPABILITY may lease (kind chat, so the task table needs
        no new kind); its prompt is a small JSON spec, never email content. W20's web tasks pass
        `engine_web`."""
        tid = self.db.create_task(conv_id, json.dumps(spec, sort_keys=True), MINI, kind="chat")
        with self.db.tx() as c:
            c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (capability, tid))
        return tid

    # -- completion (inside the completion's transaction) --

    def on_complete(self, agent_id: str, info: dict, ok: bool, result: str | None, error: str | None) -> bool:
        """True if the task was an engine task (then nothing else is posted for it). Never raises:
        a bug here must not lose the worker's completion."""
        tid = info["task_id"]
        et = self.db.one("SELECT * FROM engine_task WHERE task_id=?", (tid,))
        if et is None:
            return False
        try:
            rep = (json.loads(result or "{}") or {}).get("engine") or {}
        except ValueError:
            rep = {}
        if not isinstance(rep, dict):
            rep = {}
        with self.db.tx() as c:
            c.execute("SAVEPOINT email_path")
            try:
                if et["mode"] == "watch" and self._calendar_job(et):  # task 0084 (A8)
                    awareness_calendar.record(self.co, et, agent_id, ok, rep, error)
                elif et["mode"] == "watch" and self._style_job(et):
                    self.co.profile_learn.record(et, agent_id, ok, rep, error)  # task 0070
                elif et["mode"] == "watch" and _trackers.is_tracker_job(self.store.job(et["job_id"]) or {}):
                    _trackers.record(self.co, et, ok, rep, error)  # task 0088 (A9)
                elif et["mode"] == "watch" and messages_watch.is_messages_job(self.store.job(et["job_id"])):
                    messages_watch.record(self.co, et, ok, rep, error)  # task 0106 (M1)
                elif et["mode"] == "watch" and self._data_map_job(et):
                    _data_map.record(self.co, et, ok, rep, error)  # task 0082 (A2b)
                elif et["mode"] == "watch" and self._web_job(et):
                    self.co.web.record(et, agent_id, ok, rep, error)  # task 0054 (W20)
                elif et["mode"] == "watch":
                    self._record_watch(et, agent_id, ok, rep, error)
                elif et["mode"] == "send":
                    self._record_send(et, agent_id, ok, rep, error)
                elif et["mode"] == "undo":
                    self._record_undo(et, ok, rep, error)
                else:
                    self._record_answer(et)
                self._finish(et["task_id"], "done" if ok else "failed")
            except Exception:  # noqa: BLE001
                c.execute("ROLLBACK TO email_path")
                log.exception("email path: recording engine task %s failed", tid)
                self._finish(et["task_id"], "failed")
                if et["run_id"] is not None:
                    self.store.finish_run(et["run_id"], False, "coordinator could not record the report")
            finally:
                c.execute("RELEASE email_path")
        return True

    def _style_job(self, et) -> bool:
        job = self.store.job(et["job_id"]) if et["job_id"] is not None else None
        return (
            job is not None
            and profile_path.is_style(job)
            and getattr(self.co, "profile_learn", None) is not None
        )

    def _data_map_job(self, et) -> bool:  # task 0082 (A2b)
        job = self.store.job(et["job_id"]) if et["job_id"] is not None else None
        return job is not None and _data_map.is_data_map(job)

    def _calendar_job(self, et) -> bool:
        job = self.store.job(et["job_id"]) if et["job_id"] is not None else None
        return job is not None and awareness_calendar.is_calendar_job(job)

    def _web_job(self, et) -> bool:
        job = self.store.job(et["job_id"]) if et["job_id"] is not None else None
        return job is not None and web_path.is_web(job) and getattr(self.co, "web", None) is not None

    def _finish(self, task_id: int, state: str) -> None:
        with self.db.tx() as c:
            c.execute(
                "UPDATE engine_task SET state=?, finished_at=? WHERE task_id=? AND state='open'",
                (state, self.db.now(), task_id),
            )

    # -- watch --

    def _record_watch(self, et, agent_id: str, ok: bool, rep: dict, error: str | None) -> None:
        job = self.store.job(et["job_id"])
        if job is None:
            return
        who = dict(caller=job["caller"], scope=job["scope"], owner=job["owner"])
        if isinstance(rep.get("mail_actions"), dict):  # integration 0117 (fix f): the queue drain
            with self.db.tx() as c:
                mail_actions.apply_drained(c, person=job["owner"], drained=rep["mail_actions"], **who)
        tri = rep.get("triage") or {}
        tri_items = {i.get("item"): i for i in (tri.get("items") or []) if isinstance(i, dict)}
        with self.db.tx() as c:  # task 0086 (A5): a tracker id must be one of his active trackers
            tri_items = {k: _checked_tracker(c, job, ti) for k, ti in tri_items.items()}
        # 1. seen items + metadata (decision 13: no body)
        item_ids: dict[str, int] = {}
        key_to_mid: dict[str, str] = {}
        meta_by_mid: dict[str, dict] = {}
        for m in rep.get("messages") or []:
            mid = str(m.get("message_id") or "")[:500]
            if not mid:
                continue
            meta_by_mid[mid] = m
            if m.get("key"):
                key_to_mid[m["key"]] = mid
            iid = self._seen(job, m, tri_items.get(m.get("key")) or {})
            if iid is not None:
                item_ids[mid] = iid
        # 2. cursor
        cur = rep.get("cursor")
        if isinstance(cur, dict):
            self._set_cursor(job, cur)
        # 3. connectors and freshness
        for name, st in (rep.get("connectors") or {}).items():
            if isinstance(st, dict) and st.get("state") == "failing":
                self.connector_failing(str(name)[:60], job["scope"], str(st.get("reason") or "")[:300])
                if name == "mail_store":
                    self.store.set_status(job["job_id"], "failing", "engine")
        if rep.get("freshness") == "incident":
            self._incident(
                "harbor_engine_mail",
                "stale",
                "warning",
                "Agent Harbor: Mail on the mini is not updating",
                "The newest message in Mail's store is over 2 h old in the daytime, and starting Mail "
                "30 min ago did not help. Shelly sees no new email until Mail syncs again.",
            )
        # 4. decisions -> engine_action, effects, matters, asks
        effects = {e.get("key"): e for e in rep.get("effects") or [] if isinstance(e, dict)}
        new_matters: dict[str, int | None] = {}
        tells: list[str] = []
        # triage's relevance per Message-ID: the coordinator re-checks the consistency rule too
        rel_by_mid = {
            mid: (tri_items.get(m.get("key")) or {}).get("relevance") for mid, m in meta_by_mid.items()
        }
        for n, d in enumerate(rep.get("decisions") or []):
            if isinstance(d, dict):
                self._record_decision(
                    et,
                    job,
                    who,
                    n,
                    d,
                    effects,
                    item_ids,
                    meta_by_mid,
                    new_matters,
                    tells,
                    agent_id,
                    rel_by_mid,
                )
        # W20: model usage (decision 11) and the once-a-day notice when the cap held triage back
        if budget.is_model_run(tri):
            budget.record(
                self.db,
                **who,
                kind="triage_mail",
                job_id=job["job_id"],
                run_id=et["run_id"],
                task_id=et["task_id"],
                cost=tri.get("cost_usd"),
                model=tri.get("model"),  # task 0077
            )
            with self.db.tx() as c:  # task 0086 (A5): the brief this model run really used
                triage_brief.record_if_used(
                    c, "triage", job, et["task_id"], agent_id, tri, now=self.db.clock()
                )
        # 5. the run
        if et["run_id"] is not None:
            self.store.finish_run(
                et["run_id"], ok or bool(rep.get("retry")), None if ok else (error or "failed")
            )
        if tells and _attention_on():  # task 0083 (A7): notices go through the attention policy
            _notice_signals(self.db, job, et, tells)
        elif tells:
            self._say(et["task_id"], "\n".join(tells[:10]))

    def _seen(self, job, m: dict, ti: dict) -> int | None:
        mid = str(m["message_id"])[:500]
        source = f"mail:{str(m.get('account') or '')[:100]}"
        # Task 0060: a Shelly hand-off carries [<id>, shelly:<id>]; both are marked seen and its
        # item is the last key, so an email first triaged from INBOX gets one hand-off item more.
        keys = [str(k)[:500] for k in (m.get("seen_keys") or []) if isinstance(k, str) and k] or [mid]
        for key in keys:
            self.store.mark_seen(
                caller=job["caller"],
                scope=job["scope"],
                owner=job["owner"],
                source=source,
                external_id=key,
                job_id=job["job_id"],
            )
        row = self.db.one(
            "SELECT item_id FROM seen_item WHERE source=? AND external_id=?", (source, keys[-1])
        )
        if row is None:
            return None
        state = {"new": "triaged", "filtered": "filtered", "baseline": "baseline", "no_body": "no_body"}.get(
            m.get("state"), "triaged"
        )
        # Fix 2026-10-28: seen_item.state was always 'new'. It now carries the same outcome as
        # mail_item.state (baseline included, which has no mail_item row). First outcome wins, as
        # with mail_item's INSERT OR IGNORE: a replay or a later hand-off key does not rewrite it.
        with self.db.tx() as c:
            c.executemany(
                "UPDATE seen_item SET state=? WHERE source=? AND external_id=? AND state='new'",
                [(state, source, key) for key in keys],
            )
        if state == "baseline":
            return int(row[0])  # already in Mail before the watcher: seen, no metadata row
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO mail_item (item_id, caller, scope, owner, job_id, account, mailbox,"
                " mail_rowid, message_id, sender_address, sender_name, subject, date_received, attachments,"
                " state, relevance, category, summary, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row[0],
                    job["caller"],
                    job["scope"],
                    job["owner"],
                    job["job_id"],
                    str(m.get("account") or "")[:100],
                    str(m.get("mailbox") or "")[:40],
                    m.get("rowid") if isinstance(m.get("rowid"), int) else None,
                    mid,
                    str(m.get("sender_address") or "")[:254],
                    str(m.get("sender_name") or "")[:200],
                    str(m.get("subject") or "")[:300],
                    m.get("date_received") if isinstance(m.get("date_received"), int) else None,
                    json.dumps(m.get("attachments") or [], ensure_ascii=False)[:4000],
                    state,
                    ti.get("relevance") if ti.get("relevance") in ("act", "info", "ignore") else None,
                    str(ti.get("category") or "")[:40] or None,
                    str(ti.get("summary") or "")[:300] or None,
                    self.db.now(),
                ),
            )
            if cur.rowcount == 1 and state == "filtered":  # W22: once per email, not on a replay
                from agent_harbor.engine.rules import RuleStore

                RuleStore(self.db).mail_hits(job["scope"], str(m.get("reason") or ""))
            if cur.rowcount == 1 and state == "triaged" and ti.get("facts"):
                # task 0086 (A5): once per email; always external + pending (design 2.3 c)
                triage_brief.store_facts(c, job, int(row[0]), ti.get("facts"))
            if cur.rowcount == 1 and state == "triaged" and _attention_on():
                _mail_signal(self.db, job, int(row[0]), m, ti)  # task 0083 (A7): feeds the policy
        return int(row[0])

    def _set_cursor(self, job, cur: dict) -> None:
        def num(v):
            return int(v) if isinstance(v, int) and not isinstance(v, bool) else None

        with self.db.tx() as c:
            c.execute(
                "INSERT INTO watch_cursor (job_id, caller, scope, owner, source, mail_rowid, store_file_id,"
                " mail_since, updated_at) VALUES (?,?,?,?, 'mail', ?, ?, ?, ?) ON CONFLICT (job_id) DO UPDATE"
                " SET mail_rowid=excluded.mail_rowid, store_file_id=excluded.store_file_id,"
                " mail_since=excluded.mail_since, updated_at=excluded.updated_at",
                (
                    job["job_id"],
                    job["caller"],
                    job["scope"],
                    job["owner"],
                    num(cur.get("last_rowid")) or 0,
                    str(cur.get("file_id") or "")[:200] or None,
                    num(cur.get("since")),
                    self.db.now(),
                ),
            )

    def _record_decision(
        self,
        et,
        job,
        who,
        n,
        d,
        effects,
        item_ids,
        meta_by_mid,
        new_matters,
        tells,
        agent_id,
        rel_by_mid=None,
    ):
        typ = str(d.get("type") or "?")[:40]
        level = str(d.get("level") or "reject")
        mid = d.get("message_id") if isinstance(d.get("message_id"), str) else None
        # The coordinator does not trust the level blindly: a type outside the allowlist, or a level
        # above its policy (e.g. a send marked silent), is recorded as rejected.
        if level != "reject" and level not in X.allowed_levels(typ):
            level, d = "reject", {**d, "reason": f"level {level!r} not allowed for {typ}"}
        if (
            typ in X.WRITE_TYPES
            and level == "silent"
            and isinstance(d.get("payload"), dict)
            and d["payload"].get("target") == "family"
        ):
            # a family write is never silent (review fix): the worker's decide says tell
            level, d = "reject", {**d, "reason": "a family write must be announced (tell)"}
        if level != "reject" and mid and (typ == "matter_open" or level == "ask"):
            # Consistency (fix 2026-10-28), again here because the coordinator itself opens matters
            # and asks: a worker on older code may still send one for an item triage called
            # "ignore". Connector writes (reminders, events, drafts) already ran on the worker and
            # are recorded as they happened; the worker's decide rejects them before that.
            box = str((meta_by_mid.get(mid) or {}).get("mailbox") or "")
            why = X.relevance_conflict(
                typ, (rel_by_mid or {}).get(mid), handoff=box.casefold() == MS_SHELLY.casefold()
            )
            if why:
                level, d = "reject", {**d, "reason": why}
        payload = d.get("payload") if isinstance(d.get("payload"), dict) and level != "reject" else None
        if payload is None:
            payload = {
                "message_id": mid,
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
            origin=f"item:mail:{mid}" if mid else f"job:{job['job_id']}",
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
                metadata={
                    "type": typ,
                    "reason": str(d.get("reason") or "")[:200],
                    "message_id": (mid or "")[:120],
                },
            )
        elif level == "defer":
            state = "proposed"
        elif typ == "ignore":
            state = "done"
        elif typ == "matter_open":
            opened, prev = self._matter_opened(job, mid, aid)
            if opened:
                # Review fix: one matter per email. A hand-off of an email already triaged from
                # INBOX (or a second proposal) reuses it: no second matter, no second "New:" line.
                matter_id, state = prev, "done"
                if matter_id is not None and self.matters.available() and created:
                    self.matters.note(matter_id, "Owner handed this email over.", f"engine_action:{aid}")
            else:
                matter_id = self._open_matter(job, who, mid, payload, meta_by_mid.get(mid) or {}, tells)
                state = "done" if matter_id is not None else "proposed"
            new_matters[mid] = matter_id
        elif level == "ask":
            if created:
                self._open_ask(et, job, aid, typ, payload, meta_by_mid.get(mid) or {}, agent_id)
            return
        elif eff is not None and eff.get("state") in STATE_OF_EFFECT:
            state = STATE_OF_EFFECT[eff["state"]]
            result = json.dumps(
                {k: eff.get(k) for k in ("code", "error", "upsert", "owner") if eff.get(k) is not None}
            )
            if eff.get("connector"):
                self.connector_failing(
                    eff["connector"], job["scope"], str(eff.get("error") or "not_authorized")
                )
        if matter_id is None and mid:
            matter_id = new_matters.get(mid) or (
                self.matters.find_by_email(job["scope"], mid) if self.matters.available() else None
            )
        with self.db.tx() as c:
            c.execute(
                "UPDATE engine_action SET decision=?, reason=?, state=COALESCE(?, state),"
                " external_id=COALESCE(?, external_id), result=COALESCE(?, result), job_run_id=?,"
                " seen_item_id=?, task_id=?, matter_id=COALESCE(?, matter_id), updated_at=?"
                " WHERE action_id=?",
                (
                    level,
                    str(d.get("reason") or "")[:300],
                    state,
                    (eff or {}).get("external_id"),
                    result,
                    et["run_id"],
                    item_ids.get(mid),
                    et["task_id"],
                    matter_id,
                    self.db.now(),
                    aid,
                ),
            )
        if level == "tell" and typ in X.WRITE_TYPES and created and (eff or {}).get("state") == "done":
            meta = meta_by_mid.get(mid) or {}
            sender = meta.get("sender_name") or meta.get("sender_address") or "an email"
            about = f"{sender}: {str(meta.get('subject') or '')[:100]}"
            self.tell_write(et["task_id"], aid, typ, payload, about)  # family write: [Undo]
        # link what was done to the email's matter (reminders, events, drafts)
        if (
            matter_id is not None
            and eff is not None
            and eff.get("state") == "done"
            and self.matters.available()
        ):
            kind = {"reminder": "reminder", "calendar_event": "event"}.get(typ)
            if kind and eff.get("external_id"):
                self.matters.link(
                    matter_id, kind, str(eff["external_id"]), payload.get("title", ""), f"engine_action:{aid}"
                )
            elif typ == "draft_reply":
                self.matters.note(
                    matter_id,
                    f"Draft reply saved in Mail: {payload.get('subject', '')}",
                    f"engine_action:{aid}",
                )

    def _matter_opened(self, job, mid, aid) -> tuple[bool, int | None]:
        """(True, matter id) when this email already has a matter: one linked to the email, or an
        earlier matter_open for it that was carried out (decision tell; its target is
        matter:email:<Message-ID>, but the payload and so the key differ when the title differs).
        The id is None only while W13 matters are not on main: then the earlier "New:" line (state
        'proposed') was the record and no second line is posted."""
        found = self.matters.find_by_email(job["scope"], mid) if mid and self.matters.available() else None
        if found is not None:
            return True, int(found)
        row = self.db.one(
            "SELECT action_id, matter_id FROM engine_action WHERE scope=? AND type='matter_open'"
            " AND origin=? AND decision='tell' AND state IN ('done', 'proposed') AND action_id<>?"
            " ORDER BY action_id LIMIT 1",
            (job["scope"], f"item:mail:{mid}", aid),
        )
        if row is None:
            return False, None
        return True, (int(row["matter_id"]) if row["matter_id"] is not None else None)

    def tell_write(self, task_id: int, aid: int, typ: str, payload: dict, about: str) -> None:
        """A family reminder or event was written: one Pilot line with [Undo] (PA 4.1 'tell',
        decision 16; the same button and engine_action.result undo spec as act.EngineDesk)."""
        from agent_harbor.agents import pilot_says
        from agent_harbor.engine import act

        title = str(payload.get("title") or "")[:120]
        if typ == "calendar_event":
            when = str(payload.get("start") or "")[:16].replace("T", " ")
            text = f"Added to the family calendar: {title} ({when})"
        else:
            when = str(payload.get("due") or "")[:16].replace("T", " ")
            text = f"Added to the family reminders: {title}" + (f" (due {when})" if when else "")
        text = f"{text}. From {about}"[:400]
        row = self.db.one("SELECT payload_hash, result FROM engine_action WHERE action_id=?", (aid,))
        if row is None:
            return
        try:
            result = json.loads(row["result"] or "{}")
        except ValueError:
            result = {}
        # task 0132 (WP3 3.6b): the upsert found it already there. No [Undo]: it would remove an
        # item this write did not create (harbor-mac refuses it anyway: a different harbor URL).
        found = result.get("upsert") in ("updated", "unchanged", "linked")
        if found:
            what = "calendar" if typ == "calendar_event" else "reminders"
            how = {
                "updated": "updated it instead of adding another",
                "unchanged": "nothing new to add",
                "linked": "your own entry; left it as it is",
            }[result["upsert"]]
            text = f"Already on the family {what}: {title} ({when}); {how}"
        text = f"{text}. From {about}"[:400]
        result.update(text=text, actor="shelly")
        if not found:
            result["undo"] = {"op": "_undo_mac_write", "args": {"id": aid}}
        with self.db.tx() as c:
            c.execute(
                "UPDATE engine_action SET result=?, updated_at=? WHERE action_id=?",
                (json.dumps(result, sort_keys=True, ensure_ascii=False), self.db.now(), aid),
            )
        t = self.db.task(task_id)
        conv = self.db.conversation(t["conversation_id"]) if t is not None else None
        if conv is None:
            return
        cb = act.undo_callback(aid, row["payload_hash"])
        self.db.enqueue_outbound(
            conv["chat_id"],
            conv["message_thread_id"] or None,
            pilot_says(text),
            conv["conversation_id"],
            task_id,
            act.OUT_KIND,
            reply_markup=None if found else {"inline_keyboard": [[{"text": "Undo", "callback_data": cb}]]},
        )

    def queue_undo(self, action_id: int) -> int:
        """The owner pressed [Undo] on a family write: a worker task removes it (harbor-mac
        `cal delete` / `rem complete`, only Shelly's own item by its harbor URL)."""
        a = self.db.one("SELECT * FROM engine_action WHERE action_id=?", (action_id,))
        if a is None:
            raise ValueError("no such action")
        conv = self._conversation()
        tid = self._task(conv, {"engine": "undo", "action_id": action_id})
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO engine_task (task_id, caller, scope, owner, mode, action_id, created_at)"
                " VALUES (?,?,?,?, 'undo', ?, ?)",
                (tid, a["caller"], a["scope"], a["owner"], action_id, self.db.now()),
            )
        return tid

    def _record_undo(self, et, ok: bool, rep: dict, error: str | None) -> None:
        if et["action_id"] is None:  # task 0132 (WP3): a [Merge] of duplicates
            from agent_harbor import calendar_dedup as CD

            CD.record_merge(self.co, et, ok, rep, error)
            return
        a = self.db.one("SELECT * FROM engine_action WHERE action_id=?", (et["action_id"],))
        if a is None:
            return
        title = str(json.loads(a["payload"]).get("title") or "")[:120]
        eff = rep.get("effect") if isinstance(rep.get("effect"), dict) else {}
        if ok and eff.get("state") == "done":
            try:
                result = json.loads(a["result"] or "{}")
            except ValueError:
                result = {}
            result["removed_by_task"] = et["task_id"]
            with self.db.tx() as c:
                c.execute(
                    "UPDATE engine_action SET result=?, updated_at=? WHERE action_id=?",
                    (json.dumps(result, sort_keys=True, ensure_ascii=False), self.db.now(), et["action_id"]),
                )
            self._say(et["task_id"], f"Removed: {title}.")
        else:
            why = str(eff.get("error") or error or rep.get("decision") or "failed")[:150]
            self._say(et["task_id"], f"Could not remove {title}: {why}. Remove it by hand.")
        if eff.get("connector"):
            self.connector_failing(eff["connector"], et["scope"], str(eff.get("error") or "not_authorized"))

    def _open_matter(self, job, who, mid, payload, meta, tells) -> int | None:
        if not mid:
            return None
        title = str(payload.get("title") or "")[:200]
        due = payload.get("due_date")
        sender = meta.get("sender_name") or meta.get("sender_address") or "?"
        if self.matters.available():
            nad = payload.get("next_action_date")
            spec = MatterSpec(
                caller=who["caller"],
                scope=who["scope"],
                owner=who["owner"],
                origin=f"item:mail:{mid}",
                message_id=mid,
                title=title,
                kind=str(payload.get("kind") or ""),
                next_action=str(payload.get("next_action") or ""),
                next_action_at=f"{nad}T09:00:00" if nad else self.db.now(),
                due_at=f"{due}T23:59:00" if due else None,
                priority=str(payload.get("priority") or "normal"),
                summary=f"From {sender}: {meta.get('subject', '')}"[:300],
            )
            return self.matters.open_for_item(spec)
        # W13 not here yet: do and tell with a plain line (the action row keeps the details)
        line = f"New: {title}" + (f" (due {due})" if due else "")
        sender = meta.get("sender_name") or meta.get("sender_address")
        if sender:
            line += f". From {sender}: {str(meta.get('subject') or '')[:120]}"
        tells.append(line)
        return None

    # -- asks (risky items and questions) --

    def _open_ask(
        self,
        et,
        job,
        action_id: int,
        typ: str,
        payload: dict,
        meta: dict,
        agent_id: str,
        capability: str = ENGINE_CAPABILITY,
    ) -> None:
        conv = self.db.task(et["task_id"])["conversation_id"]
        mode = "send" if typ == "send_reply" else "answer"
        tid = self._task(conv, {"engine": mode, "action_id": action_id}, capability=capability)
        approval_id = secrets.token_hex(16) if mode == "send" else None
        sender = meta.get("sender_name") or meta.get("sender_address") or "the sender"
        subj = str(meta.get("subject") or "")[:150]
        if mode == "send":
            m = {k: payload.get(k) for k in ("to", "cc", "bcc", "subject", "body", "from")}
            text = "To: " + ", ".join(m["to"] or []) + f"\nSubject: {m['subject']}\n\n{m['body']}"
            ask = {
                "kind": "approval",
                "question": f"Send this reply to {', '.join(m['to'] or [])}?"[:800],
                "why": f"Email from {sender}: {subj}"[:300],
                "action": {"tool": "mail.send", "text": text, "summary": f"Reply about: {subj}"[:300]},
                "allow_free_text": False,
            }
        else:
            opts = [o for o in payload.get("options") or [] if isinstance(o, str)]
            ask = {
                "kind": "question",
                "question": str(payload.get("question") or "")[:800],
                "why": f"Email from {sender}: {subj}"[:300],
                "options": opts,
                "allow_free_text": True,
            }
        ask.update(caller=job["caller"], scope=job["scope"])
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO engine_task (task_id, caller, scope, owner, mode, job_id, run_id, action_id,"
                " approval_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    job["caller"],
                    job["scope"],
                    job["owner"],
                    mode,
                    job["job_id"],
                    et["run_id"],
                    action_id,
                    approval_id,
                    self.db.now(),
                ),
            )
            if mode == "send":
                c.execute(
                    "INSERT INTO engine_approval (approval_id, caller, scope, owner, action, payload_hash,"
                    " action_id, task_id, expires_at, created_at) VALUES (?,?,?,?, 'mail.send', ?,?,?, 0, ?)",
                    (
                        approval_id,
                        job["caller"],
                        job["scope"],
                        job["owner"],
                        X.mail_hash(payload),
                        action_id,
                        tid,
                        self.db.now(),
                    ),
                )
        parked = self.co.asks.park(agent_id or MINI, {"task_id": tid, "execution_id": None}, {"ask": ask})
        if not parked and mode == "answer" and ask["allow_free_text"] and ask.get("options"):
            # a question mentioning a secret may still go out with buttons only
            ask["allow_free_text"] = False
            parked = self.co.asks.park(agent_id or MINI, {"task_id": tid, "execution_id": None}, {"ask": ask})
        with self.db.tx() as c:
            if not parked:
                c.execute(
                    "UPDATE task SET status='cancelled', error=?, updated_at=? WHERE task_id=?",
                    ("Ask refused the question", self.db.now(), tid),
                )
                c.execute(
                    "UPDATE engine_task SET state='cancelled', finished_at=? WHERE task_id=?",
                    (self.db.now(), tid),
                )
                c.execute(
                    "UPDATE engine_action SET decision='ask', state='failed', reason=?, task_id=?,"
                    " updated_at=?"
                    " WHERE action_id=?",
                    ("Ask-Owner refused the question (see the Pilot note)", tid, self.db.now(), action_id),
                )
                return
            ar = c.execute(
                "SELECT ask_id, expires_at FROM ask_request WHERE task_id=? AND status='pending'"
                " ORDER BY ask_id DESC LIMIT 1",
                (tid,),
            ).fetchone()
            if mode == "send":
                exp = int(parse_iso(ar["expires_at"]).timestamp())
                c.execute(
                    "UPDATE engine_approval SET ask_id=?, expires_at=? WHERE approval_id=?",
                    (ar["ask_id"], exp, approval_id),
                )
            c.execute(
                "UPDATE engine_action SET decision='ask', state='proposed', reason=?, approval_id=?,"
                " task_id=?,"
                " updated_at=? WHERE action_id=?",
                (
                    "risky item 1: waiting for Owner's OK" if mode == "send" else "question for Owner",
                    approval_id,
                    tid,
                    self.db.now(),
                    action_id,
                ),
            )

    # -- send / answer --

    def _record_send(self, et, agent_id: str, ok: bool, rep: dict, error: str | None) -> None:
        aid = et["action_id"]
        a = self.db.one("SELECT * FROM engine_action WHERE action_id=?", (aid,))
        if a is None:
            return
        payload = json.loads(a["payload"])
        to = ", ".join(payload.get("to") or [])
        eff = rep.get("effect") if isinstance(rep.get("effect"), dict) else None
        now = self.db.now()
        if rep.get("mode") == "closed" or eff is None:
            decision = str(rep.get("decision") or "not approved")
            with self.db.tx() as c:
                c.execute(
                    "UPDATE engine_action SET state='rejected', reason=?, updated_at=? WHERE action_id=?"
                    " AND state='proposed'",
                    (f"not sent: {decision}"[:300], now, aid),
                )
            if decision == "rejected":
                self._say(et["task_id"], f"OK, the reply to {to} was not sent.")
            return
        st = STATE_OF_EFFECT.get(eff.get("state"), "failed")
        with self.db.tx() as c:
            # any attempt burns the approval (the helper's own ledger does too): fail closed
            c.execute(
                "UPDATE engine_approval SET used_at=COALESCE(used_at, ?) WHERE approval_id=?",
                (now, et["approval_id"]),
            )
            c.execute(
                "UPDATE engine_action SET state=?, external_id=COALESCE(?, external_id), result=?,"
                " updated_at=? WHERE action_id=?",
                (
                    st,
                    eff.get("external_id"),
                    json.dumps(
                        {
                            k: eff.get(k)
                            for k in ("code", "error", "upsert", "owner")
                            if eff.get(k) is not None
                        }
                    ),
                    now,
                    aid,
                ),
            )
        if eff.get("connector"):
            self.connector_failing(eff["connector"], et["scope"], str(eff.get("error") or "not_authorized"))
        msg = {
            "done": f"Sent the reply to {to}.",
            "outcome_unknown": f"I may or may not have sent the reply to {to} (no clear answer from Mail). "
            "Check Mail's Sent folder on the mini; I will not retry it.",
            "rejected": f"The reply to {to} was not sent: {eff.get('error') or 'refused'}.",
        }.get(st, f"Could not send the reply to {to}: {eff.get('error') or error or 'failed'}.")
        self._say(et["task_id"], msg)
        mid = payload.get("message_id")
        if mid and self.matters.available():
            m = self.matters.find_by_email(et["scope"], mid)
            if m is not None:
                self.matters.note(m, msg, f"engine_action:{aid}")

    def _record_answer(self, et) -> None:
        ar = self.db.one(
            "SELECT * FROM ask_request WHERE task_id=? AND status IN ('answered','resumed')"
            " ORDER BY ask_id DESC LIMIT 1",
            (et["task_id"],),
        )
        if ar is None:
            return
        a = self.db.one("SELECT * FROM engine_action WHERE action_id=?", (et["action_id"],))
        with self.db.tx() as c:
            c.execute(
                "UPDATE engine_action SET state='done', result=?, updated_at=? WHERE action_id=?",
                (
                    json.dumps({"answer": (ar["answer"] or "")[:500]}, ensure_ascii=False),
                    self.db.now(),
                    et["action_id"],
                ),
            )
        if a is not None and self.matters.available():
            mid = json.loads(a["payload"]).get("message_id")
            m = self.matters.find_by_email(et["scope"], mid) if mid else None
            if m is not None:
                self.matters.note(
                    m, f"Owner answered: {(ar['answer'] or '')[:300]}", f"ask:{ar['ask_id']}"
                )

    # -- connectors, incidents, messages --

    def connector_failing(self, connector: str, scope: str, reason: str) -> bool:
        """Mark a connector failing (PA 6.3: not_authorized -> incident, connector failing, no
        retry). True if it changed now (an incident is raised once per change)."""
        now = self.db.now()
        with self.db.tx() as c:
            row = c.execute(
                "SELECT state FROM engine_connector WHERE connector=? AND scope=?", (connector, scope)
            ).fetchone()
            if row is not None and row["state"] == "failing":
                return False
            c.execute(
                "INSERT INTO engine_connector (connector, scope, state, reason, since, updated_at)"
                " VALUES (?,?, 'failing', ?, ?, ?) ON CONFLICT (connector, scope) DO UPDATE SET"
                " state='failing', reason=excluded.reason, since=excluded.since,"
                " updated_at=excluded.updated_at",
                (connector, scope, reason[:300], now, now),
            )
            self.db.audit(
                "engine",
                "engine.connector",
                "failing",
                entity=f"connector:{connector}",
                metadata={"scope": scope, "reason": reason[:200]},
            )
        what = connector.split(":", 1)[-1] if connector.startswith("harbor_mac:") else "the Mail store"
        self._incident(
            _service(connector),
            "not_authorized" if connector.startswith("harbor_mac:") else "failing",
            "warning",
            f"Agent Harbor: Shelly lost access to {what}",
            f"{connector} answered: {reason[:200]}. Shelly stopped using it (nothing retries it). "
            "Needs a setup session (the design notes and 25.5), then reset the connector.",
        )
        return True

    def _incident(self, service: str, kind: str, severity: str, title: str, message: str) -> None:
        incidents.record_event(
            self.db,
            incidents.harbor_event(
                service, kind, severity, title, message, f"{service}:{kind}:{self.db.now()}"
            ),
        )

    def _say(self, task_id: int, text: str) -> None:
        self.co.reply_in_task_topic(task_id, text, show_task=False)


# ---- task 0083 (A7): triage items and engine notices as attention signals ---------------------------


def _attention_on() -> bool:
    """Switch `attention_delivery`: off = the direct lines of before A7, unchanged."""
    from agent_harbor.awareness import switches

    try:
        return switches.enabled("attention_delivery")
    except Exception:  # noqa: BLE001 - unreadable switch file = on (P1 contract)
        return True


def _mail_signal(c, job, item_id: int, m: dict, ti: dict) -> None:
    """One triaged email (act or info) as a signal. Urgency: triage's own field when it gives one
    (A5), else act -> today (the morning summary), info -> fyi (silent). Ignored mail: none."""
    from agent_harbor.awareness import attention as A

    rel = ti.get("relevance")
    if rel not in ("act", "info"):
        return
    urg = ti.get("urgency") if ti.get("urgency") in A.URGENCIES else ("today" if rel == "act" else "fyi")
    sender = str(m.get("sender_name") or m.get("sender_address") or "someone")[:80]
    subject = str(m.get("subject") or "")[:150]
    cat = str(ti.get("category") or rel)[:40]
    why = " ".join(str(ti.get("summary") or "").split())
    if ti.get("tracker_title"):  # task 0086 (A5): a checked tracker id (see _checked_tracker)
        why = f"{why} (tracker: {ti['tracker_title']})".strip()
    try:
        A.submit(
            c,
            A.Signal(
                caller=job["caller"],
                scope=job["scope"],
                owner=job["owner"],
                person=A.person_for(c, job["scope"]),
                source="mail",
                category=f"mail:{cat}",
                ref=f"seen:{item_id}",
                title=" ".join(f"Mail from {sender}: {subject}".split()),
                why=why[:300],
                urgency=urg,
                dedupe_key=f"mail:{item_id}",
            ),
        )
    except ValueError as e:  # a malformed signal never costs the run
        log.warning("mail signal for item %s refused: %s", item_id, e)


def _checked_tracker(c, job, ti: dict) -> dict:
    """Task 0086 (A5): triage's `tracker` kept only when it is an active tracker row of the job's
    person (its title added for the signal); an unknown id is dropped. Old reports have none."""
    if "tracker" not in ti:
        return ti
    ti = dict(ti)
    tid = ti.pop("tracker")
    title = triage_brief.tracker_title(c, triage_brief.person_of(c, job), job["scope"], tid)
    if title:
        ti["tracker"], ti["tracker_title"] = tid, title
    return ti


def _notice_signals(db, job, et, tells: list[str]) -> None:
    """The run's notices (new-matter lines, the budget note) as 'today' signals, one per line."""
    from agent_harbor.awareness import attention as A

    with db.tx() as c:
        person = A.person_for(c, job["scope"])
        for n, line in enumerate(tells[:10]):
            text = " ".join(str(line).split())[: A.MAX_TITLE]
            if not text:
                continue
            cat = "job:budget" if "cap" in text.lower() or "budget" in text.lower() else "job:notice"
            try:
                A.submit(
                    db,
                    A.Signal(
                        caller=job["caller"],
                        scope=job["scope"],
                        owner=job["owner"],
                        person=person,
                        source="job",
                        category=cat,
                        ref=f"task:{et['task_id']}:{n}",
                        title=text,
                        urgency="today",
                    ),
                )
            except ValueError as e:
                log.warning("notice signal refused: %s", e)


def reset_connector(db, connector: str, scope: str, actor: str = "owner") -> bool:
    """After a setup session: the connector is usable again (OPERATIONS 25.5)."""
    with db.tx() as c:
        cur = c.execute(
            "UPDATE engine_connector SET state='ok', reason='reset after setup', updated_at=?"
            " WHERE connector=? AND scope=? AND state='failing'",
            (db.now(), connector, scope),
        )
        db.audit(
            actor, "engine.connector", "reset", entity=f"connector:{connector}", metadata={"scope": scope}
        )
        return cur.rowcount == 1
