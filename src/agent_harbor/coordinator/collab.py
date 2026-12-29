"""Phase 4 coordinator side of multi-agent collaboration: child tasks with dependencies, the
All Agents plan -> children -> one aggregated reply flow, structured agent messages, and the
`/search` text.

Rule 1 (CLAUDE.md): nothing here runs a model or reads project files. The planning step and
every child run in a worker; the coordinator validates the plan, records the children and their
dependency graph, releases dependents when their dependencies finish, and concatenates the
children's results into one Telegram reply (mechanical aggregation, no model).
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from agent_harbor.config import KNOWN_AGENTS
from agent_harbor.db.memory import FINAL, MemoryMixin

if TYPE_CHECKING:  # pragma: no cover
    from agent_harbor.coordinator.service import Coordinator

log = logging.getLogger("agent_harbor.coordinator.collab")

CHILD_KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,19}")
CHILD_PROMPT_MAX = 8_000
# Only these task kinds may have children: a plan's steps, or a chat that fans out. A dev or
# review task never does (review finding P4-LOW: keeps their status lifecycle simple).
SPAWNING_KINDS = ("plan", "chat")
AGGREGATE_BUDGET = 3_600  # one Telegram message (4096 max) for all children together


class InvalidChildren(ValueError):
    pass


def validate_children(children, max_children: int | None = None) -> list[dict]:
    """A plan from a worker is data, never trusted: unique simple keys, known workers, non-empty
    prompts, dependencies only on siblings, no cycles. No count cap (task 0143b): `max_children`
    is only for callers that want one; None (the default) means unlimited."""
    if not isinstance(children, list) or not children:
        raise InvalidChildren("no child tasks")
    if max_children is not None and len(children) > max_children:
        raise InvalidChildren(f"at most {max_children} child tasks")
    out: list[dict] = []
    keys: set[str] = set()
    for ch in children:
        if not isinstance(ch, dict):
            raise InvalidChildren("child task must be an object")
        key = ch.get("key")
        if not isinstance(key, str) or not CHILD_KEY_RE.fullmatch(key) or key in keys:
            raise InvalidChildren("child keys must be unique, [a-z0-9-], at most 20 chars")
        keys.add(key)
        prompt = ch.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > CHILD_PROMPT_MAX:
            raise InvalidChildren(f"child {key}: prompt must be 1..{CHILD_PROMPT_MAX} chars")
        worker = ch.get("worker") or "any"
        if worker != "any" and worker not in KNOWN_AGENTS:
            raise InvalidChildren(f"child {key}: unknown worker {str(worker)[:40]}")
        deps = ch.get("depends_on") or []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise InvalidChildren(f"child {key}: depends_on must be a list of keys")
        out.append({"key": key, "prompt": prompt.strip(), "worker": worker, "depends_on": sorted(set(deps))})
    edges = {c["key"]: c["depends_on"] for c in out}
    for c in out:
        for d in c["depends_on"]:
            if d not in edges or d == c["key"]:
                raise InvalidChildren(f"child {c['key']}: depends on unknown or itself ({d[:20]})")
    if MemoryMixin.would_cycle(edges):
        raise InvalidChildren("child dependencies form a cycle")
    return out


def _norm(prompt: str | None) -> str:
    """Prompt identity for loop detection: case and whitespace do not make a request new."""
    return " ".join((prompt or "").split()).lower()


class Collaboration:
    def __init__(self, coordinator: Coordinator):
        self.c = coordinator
        self.db = coordinator.db

    @property
    def cfg(self):
        return self.c.cfg

    # ---- spawning ---------------------------------------------------------------------------

    def planner_available(self) -> bool:
        return any(self.db.has_capability(a, "plan") for a in KNOWN_AGENTS)

    def spawn(
        self, parent_task_id: int, children, *, aggregate: bool = True, actor: str = "coordinator"
    ) -> list[int]:
        """Validate and create the children of a task (one transaction with the caller). A
        child for 'any' worker goes to an online worker (mini first) or waits for any."""
        from agent_harbor.coordinator.service import GENERAL, TopicSpec

        parent = self.db.task(parent_task_id)
        if parent is None or parent["kind"] not in SPAWNING_KINDS:
            raise InvalidChildren("only plan or chat tasks may spawn children")
        valid = validate_children(children)
        rows = []
        for ch in valid:
            if ch["worker"] == "any":
                target, _ = self.c.choose_target(GENERAL, "chat")
            else:
                target, _ = self.c.choose_target(TopicSpec("child", "child", ch["worker"]), "chat")
            rows.append({**ch, "target_agent": target})
        why = self._bounce(parent, rows)
        if why:
            raise InvalidChildren(why)
        with self.db.tx():
            ids = self.db.create_child_tasks(parent_task_id, rows, aggregate=aggregate)
            self.db.audit(
                actor,
                "task.spawn",
                "ok",
                entity=f"task:{parent_task_id}",
                metadata={"children": ids, "aggregate": aggregate},
            )
            for tid, ch in zip(ids, valid, strict=True):
                self.db.audit(
                    actor,
                    "task.create",
                    "ok",
                    entity=f"task:{tid}",
                    metadata={
                        "kind": "chat",
                        "spawned_by": parent_task_id,
                        "key": ch["key"],
                        "depends_on": ch["depends_on"],
                    },
                )
        return ids

    def _bounce(self, parent, rows: list[dict]) -> str | None:
        """Task 0143f loop detection (bug detection, not a depth or count cap): a spawn that only
        sends the same request around again is refused.

        1. A child whose prompt (normalized) equals the prompt of the spawning task or of any
           ancestor in its spawned_by chain: the request bouncing back down. The one exception is
           a plan task's own children: a plan hands its request to a chat child by design (the
           "run as one task" fallback); that child spawning it again is a bounce.
        2. A child whose (prompt, target) pair already exists among the children of any task in
           the chain: the same work for the same worker, started again by a descendant.
        A repeated spawn of the same key under the same parent is the idempotent retry
        (create_child_tasks returns the existing id) and is never a loop. Any depth and any number
        of children stay allowed."""
        chain, seen = [], set()
        t = parent
        while t is not None and t["task_id"] not in seen:  # the spawned_by chain, parent first
            seen.add(t["task_id"])
            chain.append(t)
            t = self.db.task(t["spawned_by"]) if t["spawned_by"] is not None else None
        ancestors = {_norm(a["prompt"]) for a in chain if not (a is parent and a["kind"] == "plan")}
        ids = [int(a["task_id"]) for a in chain]
        marks = ",".join("?" * len(ids))
        existing = self.db.query(
            "SELECT task_id, spawned_by, child_key, prompt, target_agent FROM task"
            f" WHERE spawned_by IN ({marks})",
            tuple(ids),
        )
        mine = {r["child_key"] for r in existing if r["spawned_by"] == parent["task_id"]}
        pairs = {(_norm(r["prompt"]), r["target_agent"]) for r in existing}
        for ch in rows:
            if ch["key"] in mine:
                continue  # idempotent repeat of this parent's own spawn
            p = _norm(ch["prompt"])
            if p in ancestors:
                return f"child {ch['key']}: it repeats the request it came from (a loop)"
            if (p, ch["target_agent"]) in pairs:
                return f"child {ch['key']}: the same task for the same worker is already in this chain (loop)"
        return None

    # ---- completion hooks (inside the completion transaction) --------------------------------

    def on_plan_complete(self, agent_id: str, info: dict, ok: bool, report: dict) -> bool:
        """A planning step finished. True if the coordinator handled the reply (children spawned
        or the request re-run as one task); False: the normal reply path applies."""
        from agent_harbor.coordinator.service import agent_label

        tid = info["task_id"]
        t = self.db.task(tid)
        children = report.get("children")
        why = None
        if ok and children:
            try:
                ids = self.spawn(tid, children, actor=agent_id)
            except InvalidChildren as e:
                why = f"the plan was not usable ({e})"
            else:
                self.db.add_agent_message(
                    agent_id, "plan", {"children": [dict(c) for c in children][:10]}, task_id=tid
                )
                self.db.set_waiting_for_children(tid)
                lines = [f"Planned {len(ids)} task(s); one combined answer follows:"]
                for cid in ids:
                    ch = self.db.task(cid)
                    who = agent_label(ch["target_agent"]) if ch["target_agent"] else "any worker"
                    # no task numbers in normal chat (WP3): steps are named by position
                    deps = [
                        str(ids.index(d["task_id"]) + 1)
                        for d in self.db.dependencies_of(cid)
                        if d["task_id"] in ids
                    ]
                    after = f" after step {', '.join(deps)}" if deps else ""
                    p = ch["prompt"].replace("\n", " ")
                    lines.append(f"{ids.index(cid) + 1}. {who}{after}: {p[:120]}")
                summary = (report.get("result") or "").strip()
                if summary:
                    lines.append(summary[:500])
                self.c.reply_in_task_topic(tid, "\n".join(lines), author=agent_id)
                return True
        elif not ok:
            why = f"planning failed ({(report.get('error') or 'unknown')[:200]})"
        else:
            return False  # the planner answered directly: normal reply
        # fall back: the whole request as one task for any worker, still aggregated under the plan
        self.spawn(tid, [{"key": "all", "prompt": t["prompt"], "worker": "any"}], actor="coordinator")
        self.db.set_waiting_for_children(tid)
        self.c.reply_in_task_topic(tid, f"{why}; running the request as one task instead.")
        return True

    def after_final(self, task_id: int, agent_id: str | None = None) -> bool:
        """`task_id` reached a final state: release its dependents, and aggregate its parent's
        children once they are all final. True if this task's own reply is suppressed (it is a
        child of an aggregating parent: its result goes into the one combined reply)."""
        t = self.db.task(task_id)
        if t is None:
            return False
        released = self.db.release_dependents(task_id)
        suppressed = False
        parents = {t["spawned_by"]} | {self.db.task(d)["spawned_by"] for d, _ in released}
        if t["spawned_by"] is not None:
            parent = self.db.task(t["spawned_by"])
            if parent is not None and parent["aggregate"] and parent["aggregated_at"] is None:
                suppressed = True
                if agent_id is not None:
                    self.db.add_agent_message(
                        agent_id,
                        "result",
                        {"status": t["status"], "result": (t["result"] or t["error"] or "")[:4000]},
                        task_id=task_id,
                        receiver=None,
                    )
        if t["aggregate"]:
            parents.add(task_id)
        for pid in sorted(p for p in parents if p is not None):
            self.maybe_aggregate(pid)
        return suppressed

    def maybe_aggregate(self, parent_id: int) -> bool:
        from agent_harbor.coordinator.service import agent_label, task_tag

        p = self.db.task(parent_id)
        if p is None or not p["aggregate"] or p["aggregated_at"] is not None:
            return False
        if p["status"] not in ("waiting_for_dependency", "completed"):
            return False  # the parent itself is still running (or failed/cancelled)
        kids = self.db.children_of(parent_id)
        if not kids or any(k["status"] not in FINAL for k in kids):
            if p["status"] == "completed":
                self.db.set_waiting_for_children(parent_id)
            return False
        if not self.db.mark_aggregated(parent_id):
            return False
        per = max(300, AGGREGATE_BUDGET // len(kids))
        lines = [f"Combined answer from {len(kids)} task(s):"]
        failed = []
        for k in kids:
            ex = [e for e in self.db.executions_for_task(k["task_id"]) if e["fencing_token"] == k["fence"]]
            who = (
                agent_label(ex[-1]["agent_id"])
                if ex
                else (agent_label(k["target_agent"]) if k["target_agent"] else "no worker")
            )
            body = (
                k["result"] if k["status"] == "completed" else f"{k['status']}: {k['error'] or '-'}"
            ) or ""
            body = body.strip()
            if len(body) > per:
                body = body[:per].rstrip() + f"… (full: /task {k['task_id']})"
            if k["status"] != "completed":
                failed.append(k["task_id"])
            state = "" if k["status"] == "completed" else f" ({k['status']})"
            lines.append(f"\n— {who}{state}:\n{body}")
        self.c.reply_in_task_topic(parent_id, "\n".join(lines))
        self.db.audit(
            "coordinator",
            "task.aggregate",
            "ok",
            entity=f"task:{parent_id}",
            metadata={"children": [k["task_id"] for k in kids], "failed": failed},
        )
        if failed:
            conv = self.db.conversation(p["conversation_id"])
            self.c.alert(
                conv["chat_id"] if conv else None,
                f"Task {task_tag(parent_id)}: {len(failed)} of {len(kids)} child task(s) did not complete",
                parent_id,
            )
        return True

    def cancel_children(self, task_id: int, actor: str) -> list[int]:
        out = []
        for k in self.db.children_of(task_id):
            if k["status"] not in FINAL:
                ok, _ = self.db.cancel_task(k["task_id"], actor=actor)
                if ok:
                    out.append(k["task_id"])
                    out += self.cancel_children(k["task_id"], actor)
        return out

    # ---- search -----------------------------------------------------------------------------

    def search_text(self, query: str) -> str:
        from agent_harbor.coordinator.service import pilot_says

        q = query.strip()
        if not q:
            return pilot_says(
                "Usage: /search <text> [project:<name>]"
                " [kind:task|message|decision|context|commit|artifact|summary]"
                " [since:YYYY-MM-DD]",
            )
        rows, mode = self.db.search(q[:300])
        if not rows:
            return pilot_says(f"Nothing found for: {q[:100]}")
        titles = {c["conversation_id"]: c["title"] for c in self.db.conversations()}
        lines = [f"Results for: {q[:100]} ({mode})"]
        for r in rows:
            snippet = re.sub(r"\s+", " ", r["body"]).strip()
            words = [w for w in q.split() if ":" not in w]
            pos = min(
                (snippet.lower().find(w.lower()) for w in words if w.lower() in snippet.lower()), default=0
            )
            start = max(0, pos - 40)
            snippet = (
                ("…" if start else "")
                + snippet[start : start + 160]
                + ("…" if len(snippet) > start + 160 else "")
            )
            where = []
            if r["task_id"] is not None:
                where.append(f"/task {r['task_id']}")
            if r["conversation_id"] is not None:
                where.append(titles.get(r["conversation_id"], f"conversation {r['conversation_id']}"))
            if r["telegram_message_id"] is not None:
                where.append(f"Telegram msg {r['telegram_message_id']}")
            if r["project"]:
                where.append(f"project {r['project']}")
            ref = r["ref_id"][:12] if r["kind"] in ("commit", "decision", "context") else r["ref_id"]
            head = f"{r['kind']} {ref}"
            lines.append(f"- {head} {r['created_at'][:10]} · {' · '.join(where)}\n  {snippet}")
        return pilot_says("\n".join(lines))
