"""Phase 5 coordinator pieces: bounded `local` tasks (route, escalate), /status details.

Rule 1: this module only decides and records. The router picks local or cloud; a worker runs the
model; when a local attempt fails (guard refusal, runtime error or validator failure) ONE cloud
attempt is queued as a new task linked by ``escalated_from``, so both executions stay recorded.
Reading the backup directory is a listing of file names, nothing is opened or started. The
listing is on HomeData, so it runs only through `agent_harbor.homedata_io` (own thread, timeout,
bounded): `/status` never blocks the event loop on the external drive (incident 2026-10-26).
"""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import re
from datetime import datetime
from importlib import metadata
from pathlib import Path

from agent_harbor import homedata_io, local_tasks
from agent_harbor.config import KNOWN_AGENTS
from agent_harbor.coordinator.router import CLOUD, LOCAL, ModelRouter

log = logging.getLogger("agent_harbor.coordinator.local")

# plain encrypted files since 2026-10-26 (.tgz.enc); older .dmg images still count
BACKUP_RE = re.compile(r"^agent-harbor-(\d{8}-\d{4})\.(?:tgz\.enc|dmg)$")
USAGE = (
    "Usage: /local <class> <input>\n"
    "- /local summarize <log text>\n"
    "- /local extract <field1, field2> :: <text>\n"
    "- /local classify <label1, label2> :: <text>\n"
    "A benchmarked local model answers when the class passed its threshold and a worker has the "
    "model; its answer is validated, and anything that fails is re-run on Claude."
)


def newest_backup(staging: Path, now: datetime) -> tuple[str | None, float | None, str | None]:
    """(file name, age in hours, problem). Names carry local time YYYYMMDD-HHMM.
    BLOCKING (lists a directory): on HomeData call it only through homedata_io."""
    try:
        names = [n for n in (p.name for p in staging.iterdir()) if BACKUP_RE.match(n)]
    except OSError as e:
        return None, None, f"backup folder not readable ({type(e).__name__})"
    if not names:
        return None, None, "no backup found"
    name = max(names, key=lambda n: BACKUP_RE.match(n).group(1))
    when = datetime.strptime(BACKUP_RE.match(name).group(1), "%Y%m%d-%H%M")
    return name, (now - when).total_seconds() / 3600, None


def backup_line(name: str | None, age: float | None, problem: str | None, where: str = "") -> str:
    if problem:
        return f"Last backup: {problem}{where} (ALERT)"
    flag = " (ALERT: older than 26 h)" if age > 26 else ""
    return f"Last backup: {name}, {age:.1f} h ago{where}{flag}"


class LocalOps:
    def __init__(self, coord, router: ModelRouter | None = None):
        self.c = coord
        self.db = coord.db
        self.router = router or ModelRouter()

    # ---- routing ------------------------------------------------------------------------------

    def workers(self) -> list[dict]:
        return [
            {"agent_id": a, "online": self.c.online(a), "capabilities": self.db.capabilities(a)}
            for a in KNOWN_AGENTS
            if self.db.agent(a) is not None
        ]

    def submit(self, chat_id, thread_id, cls_word, body, update_id, telegram_message_id=None) -> int | None:
        from agent_harbor.coordinator.service import pilot_says

        with self.db.tx():
            if update_id is not None:
                existing = self.db.task_for_update(update_id)
                if existing is not None:
                    return int(existing["task_id"])
            topic = self.c.topic_for(chat_id, thread_id)
            conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
            cid = conv["conversation_id"]
            if self.db.inbound_message_exists(cid, telegram_message_id):
                return None
            mid = self.db.add_message(
                cid,
                "in",
                "user",
                f"/local {cls_word} {body}".strip()[:4000],
                telegram_message_id=telegram_message_id,
            )
            cls = local_tasks.canonical_class(cls_word)
            try:
                if cls is None or topic.key == "alerts":
                    raise local_tasks.PayloadError("unknown class" if cls is None else "not from Alerts")
                payload = local_tasks.parse_command(cls, body)
            except local_tasks.PayloadError as e:
                self.c.reply(chat_id, thread_id, pilot_says(f"{e}.\n{USAGE}"), cid)
                return None
            d = self.router.decide("local", cls, self.workers())
            prompt = json.dumps({"class": cls, "payload": payload}, ensure_ascii=False, sort_keys=True)
            tid = self.db.create_task(
                cid,
                prompt,
                d.agent,
                source_update_id=update_id,
                kind="local",
                capability_class=cls,
                route=d.route,
                local_model=d.model,
                route_reason=d.reason,
            )
            self.db.link_message_task(mid, tid)
            self.db.audit(
                "coordinator",
                "task.create",
                "ok",
                entity=f"task:{tid}",
                metadata={"kind": "local", "class": cls, **d.as_dict()},
            )
            # No "working…" placeholder (WP3): the route shows in the result footer. Only a task
            # that cannot start now gets a note (a cloud route with no worker online).
            if d.route != LOCAL and not any(w["online"] for w in self.workers()):
                self.c.reply(
                    chat_id,
                    thread_id,
                    pilot_says(
                        f"no worker is online; {cls} queued. It will run when one reconnects. "
                        f"/stop {tid} to drop it.",
                    ),
                    cid,
                    tid,
                )
            return tid

    def on_complete(self, agent_id: str, info: dict, ok: bool, result, error, report) -> None:
        """Called inside the completion transaction for kind 'local'."""
        from agent_harbor.coordinator.service import agent_label, pilot_says, says, task_tag

        conv = self.db.conversation(info["conversation_id"])
        if conv is None:
            return
        chat_id, thread_id, cid = conv["chat_id"], conv["message_thread_id"] or None, conv["conversation_id"]
        t = self.db.task(info["task_id"])
        label = agent_label(agent_id)
        if ok:
            how = (
                f"local model {t['local_model']}, output validated"
                if t["route"] == LOCAL
                else "Claude" + (", after the local model failed" if t["escalated_from"] else "")
            )
            body = f"{(result or '').strip() or '(empty result)'}\n\n({t['capability_class']} by {how})"
            self.c.reply(chat_id, thread_id, says(agent_id, body), cid, t["task_id"], agent_id)
            return
        if t["route"] == LOCAL and t["escalated_from"] is None:
            new = self.db.create_task(
                cid,
                t["prompt"],
                None,
                kind="local",
                capability_class=t["capability_class"],
                route=CLOUD,
                route_reason=f"escalated: local attempt {task_tag(t['task_id'])} failed",
                escalated_from=t["task_id"],
            )
            self.db.audit(
                "coordinator",
                "task.escalate",
                "ok",
                entity=f"task:{new}",
                metadata={"from_task": t["task_id"], "model": t["local_model"], "error": (error or "")[:300]},
            )
            self.c.reply(
                chat_id,
                thread_id,
                pilot_says(
                    f"local model {t['local_model']} on {label}: {error or 'failed'}. Escalated to Claude.",
                ),
                cid,
                t["task_id"],
            )
            return
        # task 0100 (F1): the record was written by the coordinator's failure path (one per
        # execution); the line is the final one (what it tried, the cause, [Show details]).
        from agent_harbor import failures

        rec = failures.for_execution(self.db, info.get("execution_id"))
        if rec is not None:
            text, markup = failures.final_text(rec), failures.details_markup(rec)
            failures.update(self.db, rec["failure_id"], told_at=self.db.now())
            why = f"failed ({rec['cause_class']}, failure {rec['failure_id']})"
        else:
            text, markup, why = f"failed: {error or 'unknown error'}", None, "failed"
        self.db.enqueue_outbound(
            chat_id,
            thread_id,
            says(agent_id, text),
            cid,
            t["task_id"],
            f"agent:{agent_id}",
            reply_markup=markup,
        )
        self.c.alert(
            chat_id,
            f"Task {task_tag(t['task_id'])} ({t['capability_class']}) on {label} {why}: "
            f"{error or 'unknown'}",
            t["task_id"],
        )

    # ---- diagnostics ------------------------------------------------------------------------

    async def backup_status(self) -> dict:
        """For the /status summary (task 0021): {"age": hours or None, "problem": text or None},
        same sources and timeout as backup_status_line."""
        cfg = self.c.cfg
        now = datetime.now()
        try:
            _, age, problem = await homedata_io.run(
                newest_backup, cfg.backup_staging, now, timeout=cfg.homedata_timeout_s
            )
            return {"age": age, "problem": problem}
        except homedata_io.DriveNotResponding:
            log.warning("/status: HomeData did not answer within %ss", cfg.homedata_timeout_s)
        _, age, problem = await asyncio.to_thread(newest_backup, cfg.outbox_dir, now)
        return {"age": age, "problem": "external drive not responding" + (f"; {problem}" if problem else "")}

    async def backup_status_line(self) -> str:
        """The /status backup line, read from HomeData with a hard timeout. If the drive does not
        answer, say so and show the newest internal copy (outbox) instead of blocking."""
        cfg = self.c.cfg
        now = datetime.now()
        try:
            name, age, problem = await homedata_io.run(
                newest_backup, cfg.backup_staging, now, timeout=cfg.homedata_timeout_s
            )
            return backup_line(name, age, problem)
        except homedata_io.DriveNotResponding:
            log.warning("/status: HomeData did not answer within %ss", cfg.homedata_timeout_s)
        # internal disk: a plain listing is safe here, but keep it off the loop anyway
        name, age, problem = await asyncio.to_thread(newest_backup, cfg.outbox_dir, now)
        local = f"internal copy: {problem}" if problem else f"newest internal copy {name}, {age:.1f} h ago"
        return "Last backup: external drive not responding (ALERT); " + local

    def status_lines(self, backup: str | None = None) -> list[str]:
        """`backup` is the line from backup_status_line(); this method never touches HomeData."""
        try:
            version = metadata.version("agent-harbor")
        except metadata.PackageNotFoundError:
            version = "?"
        try:
            commit = (self.c.cfg.home / "app" / ".installed-commit").read_text().strip()[:12] or "?"
        except OSError:
            commit = "unknown"
        lines = [
            f"Coordinator: agent-harbor {version}, commit {commit}, schema v{self.db.schema_version()}, "
            f"python {platform.python_version()}"
        ]
        lines.append(backup or "Last backup: not checked")
        q = self.db.queue_depth()
        total = sum(q.values())
        parts = ", ".join(f"{k} {v}" for k, v in sorted(q.items()))
        lines.append(f"Queue: {total} queued" + (f" ({parts})" if parts else ""))
        local = []
        for w in self.workers():
            caps = w["capabilities"]
            if caps.get("local"):
                models = ", ".join(caps.get("local_models") or ()) or "none present"
                state = "" if w["online"] else " (offline)"
                local.append(f"{w['agent_id']} {caps.get('local_backend', '?')}: {models}{state}")
        lines.append("Local models: " + ("; ".join(local) if local else "none advertised"))
        tested = self.router.tested_classes()
        cloud = [c for c in local_tasks.CLASSES if c not in tested]
        lines.append(
            "Local routing: "
            + (", ".join(tested) or "no class")
            + " eligible"
            + (f"; {', '.join(cloud)} -> Claude (below threshold)" if cloud else "")
        )
        return lines

    # task 0143b: the old /usage text (usage_text: notional per-run dollars of subscription runs
    # shown as cost) is gone; /usage is usage/summary.text (gateway/usage_model_commands.py).
