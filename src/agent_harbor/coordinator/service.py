"""Coordinator logic: topic routing, task creation, worker results, reconciliation, human-facing
command texts.

Rule 1 (CLAUDE.md): this module only routes and records. Model work happens in a worker, which
leases a task over the API and reports the result back. Nothing here starts a process; the
Phase 3 merge gate is reached only through the injected harbor-merge client (see review.py).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from agent_harbor import agents as registry
from agent_harbor import (  # failures: task 0099 (N0), the failure hook
    chat_retry,  # task 0131 (WP2): "try again" -> replan
    chat_timeline,  # task 0131 (WP2): topic timeline cursors
    failures,
    incidents,
    lanes,  # task 0130 (WP1): chat lane, priority, long-poll wake
    task_cards,  # task 0143: plain task notices with buttons
)
from agent_harbor.agents import pilot_says
from agent_harbor.ask import AskDesk
from agent_harbor.awareness import preview  # task 0077: preview steps (result to a file)
from agent_harbor.config import AGENT_LABELS, KNOWN_AGENTS, CoordinatorConfig
from agent_harbor.coordinator.channel import ChannelDesk
from agent_harbor.coordinator.collab import Collaboration
from agent_harbor.coordinator.folder_onboard import FolderOnboarding, make_codable_markup
from agent_harbor.coordinator.folder_onboard import is_callback as is_onboard_callback
from agent_harbor.coordinator.local_ops import LocalOps
from agent_harbor.coordinator.review import ReviewPipeline
from agent_harbor.db.repository import Database, LeaseRejected
from agent_harbor.engine import budget as engine_budget  # task 0054 (W20)
from agent_harbor.engine.act import ACT_CLASS, EngineDesk
from agent_harbor.engine.email_path import EmailPath  # task 0049 (W15)
from agent_harbor.engine.matters_adapter import MattersAdapter  # task 0050
from agent_harbor.engine.profile_path import ProfileLearn  # task 0070
from agent_harbor.engine.web_path import WebPath  # task 0054 (W20)
from agent_harbor.gateway import voice_reply  # task 0137 (WP8): voice-note replies
from agent_harbor.usage import ledger as usage_ledger  # task 0136 (WP7)

log = logging.getLogger("agent_harbor.coordinator")


@dataclass(frozen=True)
class TopicSpec:
    key: str
    name: str
    target: str | None  # None = coordinator chooses


TOPICS: tuple[TopicSpec, ...] = (
    TopicSpec("all_agents", "All Agents", None),
    TopicSpec("mac_mini", "Mac mini", "mini-worker"),
    TopicSpec("macbook", "MacBook Pro", "macbook-worker"),
    TopicSpec("alerts", "Alerts & Approvals", None),
)
TOPIC_BY_KEY = {t.key: t for t in TOPICS}
GENERAL = TopicSpec("general", "General", None)  # messages outside any topic route like All Agents
PROJECT_PREFIX = "project:"  # topic_key of a registered project's topic: project:<name>
# All Agents: prefer the always-on mini, then the MacBook, among online workers with the capability.
# The order comes from the agent registry (agents.json: the 'default' agent first).
PREFERENCE = tuple(a for a in registry.preference() if a in KNOWN_AGENTS)
CHAT_PREFERENCE = PREFERENCE  # Phase 1 name
# Task kinds whose replies show the task number. Task 0143 (the owner wants task numbers hidden):
# none. Numbers stay behind /task <n> full and the [Details] button of a notice (task_cards);
# /task, /stop <n> and /retry <n> answers still name the task he typed.
SHOW_TASK_KINDS: frozenset[str] = frozenset()
PLAN_PREFIX = "@all"
PLAN_TOPICS = ("all_agents", "general")

_MINI, _MAC = registry.display_name("mini-worker"), registry.display_name("macbook-worker")
_AGENT_CMDS = " or ".join(f"/{c} <message>" for c, _ in registry.commands())
# Task 0021: short help for the phone; the rest is behind "/help more". No internals here.
HELP_TEXT = f"""Write in a topic to talk: Mac mini is {_MINI}, MacBook Pro is {_MAC}, All Agents picks
for you ({_MINI} first).
{_AGENT_CMDS}: ask that agent from any topic (or start with @mini / inky:)
/stop: stop the latest request here (/stop <n> for a numbered task)
/new: fresh conversation in this topic (history is kept; agents stop seeing it)
/projects: open a project folder as its own topic
/topics: bring a topic back to the top (reopens or recreates it)
/selfheal: open incidents from the Mac mini watchdog
/status: who is online, backup, incidents (/status full for details)
/tasks: what is running or queued (/tasks all for the recent ones)
/find <words>, /files, /inbox: your saved files, recent ones, those waiting for you
/help more: the other tools"""
HELP_MORE = """Other tools:
/task <n>: one task (/task <n> full for every attempt, branch and commit)
/retry <n>: run a failed or stuck task again
/usage: API spend (billed) against the $100 monthly budget, and subscription runs (not billed)
/search <text>: search past messages and results
/dev <project> <objective>: a reviewed code change on a registered project
/context: what this topic's agent sees
/rules: rules made from your corrections ([Remove] on each)
/profile: how Shelly writes for you (proposals, history, undo)
/reprocess <file id>: read a saved file again (the id is in /find, /files or Details)
@all <message> in All Agents: split across both machines, one combined answer"""


def ago(ts: str | None, now) -> str:
    """'just now', '4 min ago', '2.4 h ago', '3 d ago' for an ISO time (UTC)."""
    if not ts:
        return "never"
    from agent_harbor.db.repository import parse_iso

    try:
        secs = (now - parse_iso(ts)).total_seconds()
    except ValueError:
        return ts[:16]
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 48 * 3600:
        return f"{secs / 3600:.1f} h ago"
    return f"{int(secs // 86400)} d ago"


def claude_text(row) -> str:
    """Task 0133: the worker's Claude Code version, or 'unknown since <time>' when it reported none.
    A worker reports None when `claude --version` fails (binary missing or not runnable); it does so
    at registration, which overwrites the old value, so `registered_at` is when it became unknown."""
    v = row["claude_version"]
    if v:
        return str(v)
    since = str(row["registered_at"] or "")[:16].replace("T", " ")
    return f"unknown since {since} UTC (its claude binary did not run)" if since else "unknown"


def short_machine(machine: str) -> str:
    """'Mac mini' -> 'mini', 'MacBook Pro' -> 'MacBook' (the /status summary)."""
    return machine.replace("Mac mini", "mini").replace(" Pro", "")


def first_words(text: str, n: int = 8) -> str:
    words = (text or "").split()
    return " ".join(words[:n]) + ("…" if len(words) > n else "")


def _backup_short(b: dict | None) -> str:
    if not b:
        return "Backup: not checked"
    if b.get("problem") and b.get("age") is None:
        return f"Backup: {b['problem']} ⚠️"
    age = b["age"]
    flag = "✅" if age <= 26 and not b.get("problem") else "⚠️"
    extra = f" ({b['problem']})" if b.get("problem") else (" (older than 26 h)" if age > 26 else "")
    return f"Backup: {age:.1f} h ago {flag}{extra}"


def task_tag(task_id: int) -> str:
    return "%04d" % task_id


def agent_label(agent_id: str | None) -> str:
    """User-facing name of a worker: '🐢 Shelly' (agent registry), '🐬 Pilot' otherwise."""
    return registry.display_name(agent_id)


def says(agent_id: str | None, text: str, task_id: int | None = None) -> str:
    """A reply produced by a worker: '🐢 Shelly: text', or '🐢 Shelly (task 0007): text' when the
    task number should be visible (see shown_task). Unknown agents fall back to pilot_says()."""
    p = registry.profile(agent_id)
    if p is None:
        return pilot_says(text, task_id)
    head = p.display if task_id is None else f"{p.display} (task {task_tag(task_id)})"
    return f"{head}: {text}"


def shown_task(kind: str | None, task_id: int | None) -> int | None:
    """The task number to show in a reply about a task of this kind, or None to hide it."""
    return task_id if kind in SHOW_TASK_KINDS else None


def review_summary(report: dict | None, text: str) -> str:
    rv = (report or {}).get("review") or {}
    if not rv:
        return text
    verdict = {"approve": "approve", "request_changes": "request changes"}.get(rv.get("verdict"), "?")
    from agent_harbor.coordinator.review import counts_summary

    tests = "passed" if rv.get("tests_passed") else f"FAILED (exit {rv.get('test_exit_code')})"
    tests += f" ({counts_summary(rv)})"
    lines = [
        f"Review of {rv.get('branch') or ''} at {(rv.get('sha') or '')[:12]}: {verdict}; "
        f"tests `{rv.get('test_command')}` {tests}; {len(rv.get('findings') or [])} finding(s).",
    ]
    if rv.get("review_branch_pushed"):
        lines.append(f"Published {rv.get('review_branch')} at that commit.")
    summary = (rv.get("summary") or text or "").strip()
    if summary:
        lines.append(summary if len(summary) <= 1500 else summary[:1500] + "…")
    return "\n".join(lines)


def parse_task_id(arg: str) -> int | None:
    a = arg.strip().lstrip("#")
    if not a.isascii() or not a.isdigit() or len(a) > 9:
        return None
    return int(a)


class Coordinator:
    def __init__(self, db: Database, cfg: CoordinatorConfig, merge=None):
        self.db = db
        self.cfg = cfg
        self.merge = merge  # agent_harbor.merge_gate.HarborMergeClient (None: pipeline paused)
        # task 0130 (WP1): wakes the chat lane's long-poll lease the moment a task is committed
        self.waker = lanes.LaneWaker()
        db.task_listeners.append(self.waker.notify)
        # task 0134 (WP5): live text of running chat turns (in memory; gateway drafts read it)
        from agent_harbor.coordinator.stream_hub import StreamHub

        self.stream_hub = StreamHub()
        self.review = ReviewPipeline(self)
        self.collab = Collaboration(self)
        self.local = LocalOps(self)
        self.asks = AskDesk(self)  # task 0033: Ask-the owner questions and risky-actions reports
        self.onboard = FolderOnboarding(self)  # task 0039: folder projects codable
        self.channel = ChannelDesk(self)  # task 0064: project channel for external programs
        # task 0050 (wave A integration): ONE adapter over W13's matters for W14 and W15
        self.matters_port = MattersAdapter(self.db, tz=lambda: getattr(self.cfg, "matters_tz", ""))
        # task 0048 (W14): engine calls (tool, commands, words), on W13's real matters
        self.engine_desk = EngineDesk(self, matters=self.matters_port)
        # task 0049 (W15): email path (watch runs, approvals); matters cards go to the Matters topic
        self.email = EmailPath(self, matters=self.matters_port)
        # task 0054 (W20): web watchers and page runs (school job), budget caps for engine triage
        self.web = WebPath(self, self.email)
        self.profile_learn = ProfileLearn(self, self.email)  # task 0070: profile learning run
        # task 0138: WP3's calendar/reminder duplicates in WP4's digest System section + [Merge]
        from agent_harbor import calendar_dedup

        calendar_dedup.register_digest(self)
        engine_budget.configure(cfg.matters_tz)  # task 0143b: the local day only, no caps

    def advance_pipeline(self) -> int:
        """Run the review/merge pipeline one round (calls harbor-merge; never inside a transaction)."""
        return self.review.advance() + self.onboard.advance()

    def approval_callback(self, user_id, chat_id, chat_type, data) -> tuple[str, bool]:
        if is_onboard_callback(data):  # task 0039: Make codable / confirm / cancel
            return self.onboard.on_callback(user_id, chat_id, chat_type, data)
        return self.review.approval_callback(user_id, chat_id, chat_type, data)

    # ---- routing --------------------------------------------------------------------------

    def topic_for(self, chat_id: int, thread_id: int | None) -> TopicSpec:
        row = self.db.topic_by_thread(chat_id, thread_id)
        if row is None:
            return GENERAL
        return TOPIC_BY_KEY.get(
            row["topic_key"], TopicSpec(row["topic_key"], row["name"], row["target_agent"])
        )

    def online(self, agent_id: str) -> bool:
        return self.db.is_online(agent_id, self.cfg.heartbeat_timeout_s)

    def choose_target(
        self, topic: TopicSpec, capability: str = "chat", requested: str | None = None
    ) -> tuple[str | None, bool]:
        """(target agent or None for any capable worker, whether it can start now).

        Routing rules, in order (WP3, "mini first"):
        1. A machine topic's target is binding (queued with a note while that machine is offline).
        2. An explicit target ('inky: ...', '@macbook ...') or a routing hint from the agent
           registry ('my MacBook', 'fine-tune a 30b model') is binding the same way: it is never
           silently moved to the other machine; if that worker is offline the task is queued for
           it and the user is told.
        3. Otherwise the first online worker with the capability in PREFERENCE order (Shelly,
           the mini, first; Inky only when the mini is offline or lacks the capability).
        4. Nobody capable online: None, queued for whichever capable worker comes back."""
        if topic.target is not None:
            return topic.target, self.online(topic.target)
        if requested is not None:
            return requested, self.online(requested) and self.db.has_capability(requested, capability)
        for agent in PREFERENCE:
            if self.online(agent) and self.db.has_capability(agent, capability):
                return agent, True
        return None, False

    def submit_chat(
        self,
        chat_id: int,
        thread_id: int | None,
        text: str,
        update_id: int | None,
        telegram_message_id: int | None = None,
        preamble: str | None = None,
        agent: str | None = None,
    ) -> int | None:
        """Record the user's message, create a task, and queue the acknowledgement. Returns task_id.

        One transaction: message, task, audit row and acknowledgement are stored together or not
        at all. Idempotent per Telegram update: replaying an update after a crash (recovery)
        returns the task created the first time and records nothing new.

        `preamble` (task 0015, Selfheal topic): context put in front of the message in the task
        prompt only; the stored message stays what the owner wrote.

        `agent` (task 0021, '/mini <message>'): a chat task for exactly that worker from any topic.
        It overrides the topic's own target and project binding to dev tasks, and is never planned;
        the reply comes back to this topic."""
        with self.db.tx():
            if update_id is not None:
                existing = self.db.task_for_update(update_id)
                if existing is not None:
                    return int(existing["task_id"])
            topic = self.topic_for(chat_id, thread_id)
            conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
            if self.db.inbound_message_exists(conv["conversation_id"], telegram_message_id):
                return None  # recorded before (e.g. the alerts topic, which creates no task)
            mid = self.db.add_message(
                conv["conversation_id"], "in", "user", text, telegram_message_id=telegram_message_id
            )
            if agent is not None:
                body = f"{preamble}\n\n{text}" if preamble else text
                # target=None: the command's agent is binding here, not the topic's own machine
                return self._create(
                    chat_id,
                    thread_id,
                    conv,
                    replace(topic, target=None),
                    body,
                    update_id,
                    "chat",
                    None,
                    agent,
                    mid,
                )
            # task 0131 (design 3.7): with chat_prompt_v2 on, a message in the alerts topic is a
            # normal chat turn (the alert it replies to is bound by WP3's card binding)
            if topic.key == "alerts" and not chat_retry._on(chat_retry.SWITCH):
                self.reply(
                    chat_id,
                    thread_id,
                    pilot_says(
                        "This topic is for alerts and approvals. Ask in Mac mini, MacBook Pro or All Agents.",
                    ),
                    conv["conversation_id"],
                )
                return None
            if topic.key.startswith(PROJECT_PREFIX):
                project = topic.key[len(PROJECT_PREFIX) :]
                return self._create_dev(chat_id, thread_id, conv, topic, project, text, update_id, mid)
            # task 0131 (design 3.7): "try again" after a missing-capability failure starts the replan
            # (build the tool, rerun); any other "try again" turn is told to recheck its tools
            retry = chat_retry.on_message(self, conv, text)
            if retry.handled:
                return None
            if retry.preamble:
                preamble = f"{preamble}\n\n{retry.preamble}" if preamble else retry.preamble
            requested, body = registry.parse_explicit_target(text)
            if requested is not None and requested not in KNOWN_AGENTS:
                requested, body = None, text  # registry entry without a worker token: ignore
            word, _, rest = text.partition(" ")
            explicit = topic.key in PLAN_TOPICS and word.lower() == PLAN_PREFIX and bool(rest.strip())
            if requested is None and not explicit and topic.target is None:
                hinted = registry.hinted_agent(text)  # mini first; Inky for MacBook/heavy-ML asks
                requested = hinted if hinted in KNOWN_AGENTS else None
            kind = "chat"
            if topic.key in PLAN_TOPICS:
                if explicit:
                    body = rest.strip()
                if (explicit or (self.cfg.all_agents_planning and requested is None)) and (
                    self.collab.planner_available()
                ):
                    kind = "plan"
            if preamble:
                body = f"{preamble}\n\n{body}"
            return self._create(chat_id, thread_id, conv, topic, body, update_id, kind, None, requested, mid)

    def submit_dev(
        self,
        chat_id: int,
        thread_id: int | None,
        project: str,
        objective: str,
        update_id: int | None,
        telegram_message_id: int | None = None,
    ) -> int | None:
        """`/dev <project> <objective>`: a write-capable task, only for a registered project."""
        with self.db.tx():
            if update_id is not None:
                existing = self.db.task_for_update(update_id)
                if existing is not None:
                    return int(existing["task_id"])
            topic = self.topic_for(chat_id, thread_id)
            conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
            if self.db.inbound_message_exists(conv["conversation_id"], telegram_message_id):
                return None
            mid = self.db.add_message(
                conv["conversation_id"],
                "in",
                "user",
                f"/dev {project} {objective}".strip()[:4000],
                telegram_message_id=telegram_message_id,
            )
            if topic.key == "alerts":
                self.reply(
                    chat_id,
                    thread_id,
                    pilot_says("Development tasks are not started from Alerts."),
                    conv["conversation_id"],
                )
                return None
            if not objective.strip():
                self.reply(
                    chat_id,
                    thread_id,
                    pilot_says("Usage: /dev <project> <objective>"),
                    conv["conversation_id"],
                )
                return None
            return self._create_dev(
                chat_id, thread_id, conv, topic, project, objective.strip(), update_id, mid
            )

    def _folder_project(self, chat_id: int, thread_id: int | None, name: str):
        """The /projects folder binding this topic belongs to, or one with that name (or None)."""
        if thread_id is not None:
            row = self.db.one(
                "SELECT * FROM project_binding WHERE chat_id=? AND message_thread_id=?", (chat_id, thread_id)
            )
            if row is not None:
                return row
        return self.db.one(
            "SELECT * FROM project_binding WHERE chat_id=? AND lower(name)=? ORDER BY binding_id LIMIT 1",
            (chat_id, name.lower()),
        )

    def dev_author(self, project_row, text: str) -> str | None:
        """Default author of a dev task (2026-10-27 coding with cross-review): an explicit target
        ('inky: ...') or a routing hint (heavy ML, 'my MacBook') wins; otherwise the project's home
        agent (Shelly for mini projects, Inky for MacBook projects). The reviewer is always the
        other worker (the review task excludes the author)."""
        requested, _body = registry.parse_explicit_target(text)
        if requested in KNOWN_AGENTS:
            return requested
        hinted = registry.hinted_agent(text)
        if hinted in KNOWN_AGENTS and hinted != registry.default_agent():
            return hinted
        home = project_row["home_agent"] if "home_agent" in project_row.keys() else None
        # binding only if the home agent is set up for dev (queued while it is offline); a worker
        # without the dev capability would never take it, so then any dev-capable worker writes
        if home in KNOWN_AGENTS and self.db.has_capability(home, "dev"):
            return home
        return None

    def _create_dev(
        self, chat_id, thread_id, conv, topic, project, objective, update_id, inbound=None
    ) -> int | None:
        p = self.db.project(project)
        if p is None:  # task 0039: a codable folder answers to its folder name too
            bound = self._folder_project(chat_id, thread_id, project)
            if bound is not None and bound["project"] and bound["name"].lower() == project.lower():
                p = self.db.project(bound["project"])
                project = bound["project"] if p is not None else project
        if p is None:
            names = ", ".join(p["name"] for p in self.db.projects()) or "none"
            folder = self._folder_project(chat_id, thread_id, project)
            if folder is not None:
                # A /projects folder (HomeData/Projects or the MacBook's ~/Projects) is not a
                # harbor repo: no authoritative bare repo, so no task branch, review or merge.
                fp = registry.profile(folder["machine"])
                where = f" on the {fp.machine}" if fp is not None else ""
                text = (
                    f"{folder['name']} is a project folder{where}, not a harbor repo, so I can't run a "
                    f"reviewed code change (/dev) on it. Reviewed coding works on: {names}. Chat in the "
                    "folder's topic still works, but nothing done there is reviewed or merged."
                )
                if folder["machine"] == "mini-worker":  # task 0039 (MacBook folders: deferred)
                    text += " To make it a harbor repo, press Make codable (or send /codable in its topic)."
                    self.db.enqueue_outbound(
                        chat_id,
                        thread_id,
                        pilot_says(text),
                        conv["conversation_id"],
                        None,
                        "coordinator",
                        reply_markup=make_codable_markup(folder["binding_id"]),
                    )
                    self.db.audit(
                        "coordinator",
                        "task.create",
                        "refused",
                        metadata={"reason": "unregistered project", "project": project[:100]},
                    )
                    return None
            else:
                text = (
                    f"Project '{project[:60]}' is not registered; no task created. It is not a harbor repo. "
                    f"Reviewed coding works on: {names}."
                )
            self.reply(chat_id, thread_id, pilot_says(text), conv["conversation_id"])
            self.db.audit(
                "coordinator",
                "task.create",
                "refused",
                metadata={"reason": "unregistered project", "project": project[:100]},
            )
            return None
        author = None if topic.target is not None else self.dev_author(p, objective)
        return self._create(
            chat_id, thread_id, conv, topic, objective, update_id, "dev", project, author, inbound
        )

    def _create(
        self, chat_id, thread_id, conv, topic, text, update_id, kind, project, requested, inbound=None
    ) -> int:
        cid = conv["conversation_id"]
        target, online = self.choose_target(topic, kind, requested)
        # task 0130 (WP1): he is waiting for this one: priority 0; chat/plan in the chat lane
        lane, priority = lanes.submit_fields(kind)
        task_id = self.db.create_task(
            cid,
            text,
            target,
            source_update_id=update_id,
            kind=kind,
            project=project,
            lane=lane,
            priority=priority,
        )
        if inbound is not None:  # the user's message is the task's origin (search backlinks)
            self.db.link_message_task(inbound, task_id)
        self.db.audit(
            "coordinator",
            "task.create",
            "ok",
            entity=f"task:{task_id}",
            metadata={
                "conversation_id": cid,
                "target": target,
                "topic": topic.key,
                "kind": kind,
                "project": project,
            },
        )
        # No "working…" placeholder: a task that starts now gets only its final reply (the gateway
        # shows a typing indicator). Dev tasks are work items: they get one line with the number
        # and branch. A task that cannot start now gets a clear queued note with /cancel.
        what = ""
        if kind == "plan":
            what = " planning the split across the machines"
        if kind == "dev":  # task 0143: no branch name or task number in his view
            what = f" a code change to {project}"
        if online:
            if kind != "dev":
                return task_id
            ack = f"Started{what} with {agent_label(target)}."
        elif target is None:
            need = {"dev": "a worker that can run development tasks", "plan": "a worker that can plan"}.get(
                kind, "a worker"
            )
            ack = (
                f"no {need.split(' ', 1)[1]} is online; queued{what}. It will run when one reconnects. "
                "/stop here drops it."
            )
        else:
            p = registry.profile(target)
            where = f" (the {p.machine})" if p is not None else ""
            ack = (
                f"{agent_label(target)}{where} is offline; queued{what}. It will run when it reconnects. "
                "/stop here drops it."
            )
        self.reply(chat_id, thread_id, pilot_says(ack, shown_task(kind, task_id)), cid, task_id)
        return task_id

    def starts_now(self, task_id: int | None) -> bool:
        """True if the task has a target worker that is online (gateway: typing indicator)."""
        t = self.db.task(task_id) if task_id is not None else None
        return t is not None and t["target_agent"] is not None and self.online(t["target_agent"])

    def reply(
        self,
        chat_id: int,
        thread_id: int | None,
        text: str,
        conversation_id: int | None = None,
        task_id: int | None = None,
        author: str | None = None,
        reply_markup: dict | None = None,
    ) -> int:
        kind = f"agent:{author}" if author else "coordinator"
        if author:  # task 0131 (T8): a raw run error is never sent as an agent's words
            plain = failures.scrub_reply(text)
            if plain is not None and plain != text:
                text = says(author, plain)
        if reply_markup is not None:  # task 0143: plain notices carry their buttons
            return self.db.enqueue_outbound(
                chat_id, thread_id, text, conversation_id, task_id, kind, reply_markup=reply_markup
            )
        return self.db.enqueue_outbound(chat_id, thread_id, text, conversation_id, task_id, kind)

    def reply_in_task_topic(
        self,
        task_id: int,
        text: str,
        author: str | None = None,
        show_task: bool | None = None,
        reply_markup: dict | None = None,
    ) -> None:
        """show_task: None = by task kind (shown_task); True for notices that name /retry or
        /cancel with the number anyway ("needs you")."""
        t = self.db.task(task_id)
        conv = self.db.conversation(t["conversation_id"]) if t is not None else None
        if conv is None:
            return
        shown = task_id if show_task else (None if show_task is False else shown_task(t["kind"], task_id))
        self.reply(
            conv["chat_id"],
            conv["message_thread_id"] or None,
            says(author, text, shown) if author else pilot_says(text, shown),
            conv["conversation_id"],
            task_id,
            author,
            reply_markup,
        )

    # ---- worker results ---------------------------------------------------------------------

    def accept_completion(
        self, agent_id: str, execution_id: int, report: dict, via: str = "complete"
    ) -> dict:
        """Record a worker's outcome and queue the Telegram reply in ONE transaction, exactly once
        per idempotency key (execution_id:fencing_token). Raises LeaseRejected when stale."""
        ok = report.get("status") == "completed"
        rejected: LeaseRejected | None = None
        with self.db.tx():
            try:
                info = self._complete(agent_id, execution_id, report, ok, via)
            except LeaseRejected as e:  # keep the 'superseded' record: commit, then raise
                rejected = e
            else:
                if not info.get("duplicate"):
                    self._record_memory(agent_id, info, report)
                    self.on_complete(agent_id, info, ok, report.get("result"), report.get("error"), report)
                    usage_ledger.record_completion(self.db, agent_id, info, report)  # task 0136
        if rejected is not None:
            raise rejected
        return info

    def _complete(self, agent_id: str, execution_id: int, report: dict, ok: bool, via: str) -> dict:
        return self.db.complete_execution(
            agent_id,
            execution_id,
            int(report["fencing_token"]),
            ok=ok,
            result=report.get("result"),
            error=report.get("error"),
            session_id=report.get("session_id"),
            cost_usd=report.get("cost_usd"),
            num_turns=report.get("num_turns"),
            duration_ms=report.get("duration_ms"),
            claude_version=report.get("claude_version"),
            model=report.get("model"),
            via=via,
            branch=report.get("branch"),
            base_sha=report.get("base_sha"),
            commit_sha=report.get("commit_sha"),
            context_tokens=report.get("context_tokens"),
            summary=report.get("summary"),
            rollover_turns=self.cfg.rollover_turns,
            rollover_tokens=self.cfg.rollover_tokens,
            local=report.get("local") if isinstance(report.get("local"), dict) else None,
        )

    def _record_memory(self, agent_id: str, info: dict, report: dict) -> None:
        """Provenance, project documents and artifacts the worker reported (same transaction)."""
        t = self.db.task(info["task_id"])
        if t is None:
            return
        ctx = report.get("context")
        if isinstance(ctx, dict):
            self.db.record_context_report(
                info["execution_id"], t["task_id"], t["conversation_id"], agent_id, t["project"], ctx
            )
            if report.get("status") == "completed" and isinstance(ctx.get("timeline"), dict):
                # task 0131 (design 3.4): the model has now seen this topic up to these rows
                with self.db.tx() as c:
                    chat_timeline.advance(c, t["conversation_id"], ctx["timeline"])
            # the worker's revision is only a hint to re-read main; the content comes from git
            claimed = ctx.get("revision")
            if t["project"] and isinstance(claimed, str):
                p = self.db.project(t["project"])
                if p is not None and p["context_revision"] != claimed:
                    self.review.docs_due(t["project"])
        arts = report.get("artifacts")
        if isinstance(arts, list) and arts:
            self.db.add_artifacts(t["task_id"], info["execution_id"], agent_id, arts)

    def on_complete(
        self,
        agent_id: str,
        info: dict,
        ok: bool,
        result: str | None,
        error: str | None,
        report: dict | None = None,
    ) -> None:
        # task 0033 review fix 5: an answer resumed by this execution is delivered now that its
        # outcome is recorded (before park: a new question would cancel an 'answered' row)
        if info.get("execution_id") is not None:
            from agent_harbor.ask import mark_resumed

            with self.db.tx() as c:
                mark_resumed(c, info["execution_id"])
        # task 0127: a successful model run ends that machine's Claude login outage (resumes jobs)
        from agent_harbor import login_outage

        login_outage.on_complete(self, agent_id, info, ok, report)
        conv = self.db.conversation(info["conversation_id"])
        if conv is None:
            return
        chat_id, thread_id = conv["chat_id"], conv["message_thread_id"] or None
        task_id = info["task_id"]
        label = agent_label(agent_id)
        # task 0077: an awareness preview step writes its result to a file, never to Telegram
        if preview.on_complete(self, info, ok, result, error):
            if not ok:  # round 2 (0118 d): a failed preview step still writes its run_failure row
                failures.coordinator_failed(
                    self, agent_id, info, error, report, origin="preview", record_only=True
                )
            return
        if not ok:
            # task 0100 (F1): every failed execution writes exactly one run_failure row (deduped
            # per execution; a job step's row is merged with its job run's), then F2/F3 handlers
            failures.coordinator_failed(self, agent_id, info, error, report)
        # task 0089 (A2c): a routed reminder's step posts its own line ("Added milk to Super." [Undo])
        from agent_harbor.awareness import list_routing

        if list_routing.on_complete(self, info, ok, result, error):
            return
        # task 0049 (W15): email path steps record their own report (and park their own asks)
        if self.email.on_complete(agent_id, info, ok, result, error):
            return
        # task 0033: risky-actions matches of this run (Pilot line); a question parks the task
        self.asks.report_risky(agent_id, info, report)
        if report and report.get("ask") and self.asks.park(agent_id, info, report):
            return
        if info.get("kind") == "local":
            self.local.on_complete(agent_id, info, ok, result, error, report)
            return
        if self.onboard.on_complete(agent_id, info, ok, result, error):  # task 0039
            return
        if info.get("kind") == "review":
            self.review.on_review_complete(agent_id, info, ok, report, error)
        if info.get("kind") == "plan" and self.collab.on_plan_complete(agent_id, info, ok, report or {}):
            self.collab.after_final(task_id, agent_id)
            return
        if self.collab.after_final(task_id, agent_id):
            return  # a child of an aggregating task: its result is part of the one combined reply
        if ok:
            body = (result or "").strip() or "(empty result)"
            if info.get("kind") == "dev" and info.get("commit_sha"):
                body += f"\n\nBranch {info['branch']} at {info['commit_sha'][:12]} pushed for review."
            if info.get("kind") == "review":
                body = review_summary(report, body)
            shown = shown_task(info.get("kind"), task_id)
            self.reply(
                chat_id, thread_id, says(agent_id, body, shown), conv["conversation_id"], task_id, agent_id
            )
            voice_reply.maybe_enqueue(self, task_id, body, chat_id, thread_id)  # task 0137 (WP8)
            if info.get("kind") == "dev":
                if info.get("commit_sha"):
                    self.review.on_dev_complete(agent_id, info)
                else:
                    self.review.on_dev_no_change(info)
            return
        # task 0100 (F1, handoff item 1.4): the plain line from the record ("I ran out of steps on
        # this (8 of 8). Checking why and trying another way." or the final line with [Show
        # details]). Direct reply to his own request, at any hour (never attention-batched).
        msg, markup, alert = failures.failed_reply(self, info, error)
        shown = shown_task(info.get("kind"), task_id)
        self.db.enqueue_outbound(
            chat_id,
            thread_id,
            says(agent_id, msg, shown),
            conv["conversation_id"],
            task_id,
            f"agent:{agent_id}" if agent_id else "coordinator",
            reply_markup=markup,
        )
        self.alert(chat_id, f"Task {task_tag(task_id)} in {conv['title']} on {label} {alert}", task_id)

    def spawn_from_worker(
        self,
        agent_id: str,
        task_id: int,
        execution_id: int,
        fencing_token: int,
        children: list,
        aggregate: bool,
    ) -> list[int]:
        """POST /v1/tasks/<id>/children: only the current lease holder of that task may spawn,
        and only from a plan or chat task (dev and review tasks keep their simple status
        lifecycle; their children would make a completed dev task wait again)."""
        from agent_harbor.coordinator.collab import SPAWNING_KINDS, InvalidChildren

        with self.db.tx() as c:
            e = self.db.check_lease(agent_id, execution_id, fencing_token)
            if e["task_id"] != task_id:
                raise LeaseRejected("execution belongs to another task")
            parent = self.db.task(task_id)
            kind = parent["kind"]
            if kind not in SPAWNING_KINDS:
                raise InvalidChildren(f"a {kind} task cannot spawn children (only plan or chat tasks)")
            HANDOFF_KEY = lanes.HANDOFF_KEY  # noqa: N806 - Rule 1: no worker import here
            handoff = [c for c in children if isinstance(c, dict) and c.get("key") == HANDOFF_KEY]
            # task 0142: a hand-over never hands over again (no Inky <-> Shelly ping-pong)
            if handoff and (parent["spawned_by"] is not None or parent["child_key"] == HANDOFF_KEY):
                raise InvalidChildren("a handed-over turn cannot hand over again")
            if handoff:
                # the instruction is the owner's own stored message, never the worker's copy of the
                # prompt (preambles carry fenced email text): appended here, from the database
                m = self.db.one(
                    "SELECT text FROM message WHERE task_id=? AND direction='in' AND author='user'"
                    " ORDER BY message_id LIMIT 1",
                    (task_id,),
                )
                words = (m["text"] if m is not None else "").strip()[:4000]
                if words:
                    children = [
                        c | {"prompt": f"{c['prompt']}\n\nOwner's message (the instruction):\n{words}"}
                        if c in handoff
                        else c
                        for c in children
                    ]
            ids = self.collab.spawn(task_id, children, aggregate=aggregate, actor=agent_id)
            if handoff:
                # task 0142: the owner is waiting for it: the chat lane, priority 0 (like his message)
                lane, priority = lanes.submit_fields("chat")
                for cid in ids:
                    if self.db.task(cid)["child_key"] == HANDOFF_KEY:
                        c.execute(
                            "UPDATE task SET lane=?, priority=? WHERE task_id=? AND status='queued'",
                            (lane, priority, cid),
                        )
                self.db.wake_lanes(lane)
            return ids

    def replay(self, agent_id: str, entries: list[dict]) -> list[dict]:
        """Reconcile a worker's journal with the recorded leases (ARCHITECTURE.md §6).

        Per entry: an outcome on the current fence is accepted exactly once; a repeat is a
        duplicate; a stale fence is superseded; a lease the journal shows never started goes back
        to the queue. An interrupted run with no outcome resumes by itself when resume.decide()
        says repeating it is safe (0143c), else the owner is asked in the originating topic.
        Reconciling executions the journal does not mention are handled the same way."""
        results = []
        seen: set[int] = set()
        for entry in entries:
            eid, fence = int(entry["execution_id"]), int(entry["fencing_token"])
            seen.add(eid)
            verdict = self.db.classify_replay(agent_id, eid, fence)
            if verdict == "current":
                verdict = self._replay_current(agent_id, eid, fence, entry)
            self.db.audit(
                agent_id,
                "journal.replay",
                verdict,
                entity=f"execution:{eid}",
                metadata={"state": entry.get("state"), "fencing_token": fence},
            )
            results.append({"execution_id": eid, "result": verdict})
        for e in self.db.unreplayed_reconciling(agent_id):
            if e["execution_id"] in seen:
                continue
            self.db.mark_replayed(e["execution_id"])
            what = f"{agent_label(agent_id)} came back without a record of it"
            self._resume_or_ask(agent_id, e["execution_id"], None, False, what)
        return results

    def _replay_current(self, agent_id: str, eid: int, fence: int, entry: dict) -> str:
        outcome = entry.get("outcome")
        state = entry.get("state")
        if outcome:
            report = dict(outcome)
            report["fencing_token"] = fence
            try:
                info = self.accept_completion(agent_id, eid, report, via="replay")
            except LeaseRejected:
                return "superseded"
            return "duplicate" if info.get("duplicate") else "accepted"
        if state == "leased":  # never started: nothing ran, nothing to undo
            return "requeued" if self.db.requeue_unstarted(agent_id, eid) else "superseded"
        cps = entry.get("checkpoints") or []
        checkpoint = str(cps[-1].get("name"))[:60] if cps else None
        return self._resume_or_ask(
            agent_id, eid, checkpoint, bool(entry.get("pid_alive")), f"{agent_label(agent_id)} restarted"
        )

    def _resume_or_ask(
        self, agent_id: str, eid: int, checkpoint: str | None, pid_alive: bool, what: str
    ) -> str:
        """0143c: an interrupted run resumes from its checkpoint without the owner unless repeating
        it is unsafe (resume.py has the rule). Returns the replay verdict."""
        from agent_harbor import resume

        e = self.db.execution(eid)
        t = self.db.task(e["task_id"]) if e is not None else None
        if e is None or t is None:
            return "rejected"
        ok, why = resume.decide(self.db, e, t, pid_alive=pid_alive)
        if ok and resume.resume(self.db, agent_id, eid, checkpoint):
            log.info("task %s: interrupted by a restart, resumed (checkpoint %s)", t["task_id"], checkpoint)
            return "resumed"
        if ok:  # moved on meanwhile (cancelled, retried): nothing to resume or ask
            return "superseded"
        self._ask(
            t["task_id"],
            # needs_you names the task itself (task_cards.what): the reason does not repeat it
            f"{what} in the middle of it, and I did not run it again: {why}",
        )
        return "attention"

    def _ask(self, task_id: int, reason: str) -> None:
        """'needs you' in the task's topic, once per reason. Plain words, no task number in the
        visible text (0143c); /retry and /stop with no number act on this topic's task."""
        if not self.db.flag_attention(task_id, reason):
            return
        self.reply_in_task_topic(  # task 0143: plain words and buttons, no task number
            task_id,
            task_cards.needs_you(self.db.task(task_id), reason),
            show_task=False,
            reply_markup=task_cards.attention_markup(task_id),
        )
        self.db.mark_attention_notified(task_id)

    def alert(self, chat_id: int | None, text: str, task_id: int | None = None) -> None:
        row = (
            self.db.topic_by_key(chat_id, "alerts")
            if chat_id is not None
            else self.db.any_topic_by_key("alerts")
        )
        if row is None:
            log.warning("alert without an Alerts topic: %s", text)
            return
        self.db.enqueue_outbound(
            row["chat_id"],
            row["message_thread_id"],
            pilot_says(text, task_id),
            None,
            task_id,
            "alert",
        )

    def maintenance(self) -> None:
        """Periodic: overdue leases and silent workers -> reconciling (never failed, never rerun);
        The owner hears about a reconciling task only once it passes the attention threshold."""
        self.db.reconcile_overdue()
        self.asks.expire_due()  # task 0033: unanswered questions past their expiry
        self._send_reconcile()  # task 0065 review: every send in the helper ledger had an Approve
        self.channel.expire_due()  # task 0064: unanswered program questions past their expiry
        self._purge_profile_drafts()  # release 2 review: corrected drafts kept 90 days
        self._awareness_hooks()  # task 0077: awareness hook points (each package fills its module)
        for agent, held in self.db.mark_stale_agents_unreachable(self.cfg.heartbeat_timeout_s):
            log.info("worker %s unreachable (no heartbeat); reconciling tasks %s", agent, held)
            self.db.audit(
                "coordinator",
                "agent.unreachable",
                "ok",
                entity=f"agent:{agent}",
                metadata={"reconciling": held},
            )
            self._worker_incident(agent)
        self._worker_recovered()
        for t in self.db.attention_due(self.cfg.reconcile_attention_s):
            with self.db.tx():
                ex = [
                    e for e in self.db.executions_for_task(t["task_id"]) if e["fencing_token"] == t["fence"]
                ]
                who = agent_label(ex[-1]["agent_id"]) if ex else "its worker"
                # 0143c: plain words, no task number; when the worker comes back, replay resumes
                # the run by itself if that is safe (resume.py), so he only acts if he wants to
                # 0143e: a reason already recorded (e.g. _resume_or_ask: "... and I did not run it
                # again") is final; only the plain "not reported back" case may still finish late
                given = t["attention_reason"]
                reason = given or (
                    f"{who} has not reported back for over {self.cfg.reconcile_attention_s // 60} min"
                )
                self.reply_in_task_topic(  # task 0143: plain words and buttons, no task number
                    t["task_id"],
                    task_cards.needs_you(t, reason, late_ok=None if given else who),
                    show_task=False,
                    reply_markup=task_cards.attention_markup(t["task_id"]),
                )
                self.db.mark_attention_notified(t["task_id"])

    def _awareness_hooks(self) -> None:
        """Task 0077 P1: the awareness hook points (awareness/hooks.py HOOKS): hourly memory
        pruning (A1), nightly 03:30 consolidation (A6), attention tick and summaries schedule (A7),
        calendar and reminders watch jobs (A8). Each is a no-op in its owning module until filled,
        gated by its kill switch. Never raises."""
        try:
            if getattr(self, "_aw_hooks", None) is None:
                from agent_harbor.awareness.hooks import HookRunner, state_path

                tz = getattr(self.cfg, "matters_tz", "") or ""
                self._aw_hooks = HookRunner(state_path(self.cfg.home), tz)
            self._aw_hooks.run(self)
        except Exception:  # noqa: BLE001 - maintenance must go on
            log.exception("awareness hooks failed")

    def _purge_profile_drafts(self) -> None:
        """At most hourly: blank profile_correction.draft_excerpt older than 90 days. Never raises."""
        import time as _time

        if _time.monotonic() - getattr(self, "_drafts_purged_at", -1e9) < 3600:
            return
        self._drafts_purged_at = _time.monotonic()
        try:
            from agent_harbor import profile

            n = profile.purge_draft_excerpts(self.db)
            if n:
                days = profile.DRAFT_RETENTION_DAYS
                log.info("profile: blanked %d corrected drafts older than %d days", n, days)
        except Exception as e:  # noqa: BLE001 (an older database without migration 0026, or a busy one)
            log.warning("profile draft purge failed: %s", e)

    def _send_reconcile(self) -> None:
        """At most every 15 min (send_reconcile.INTERVAL_S, by the coordinator's clock)."""
        from agent_harbor import send_reconcile

        now = self.db.clock()
        last = getattr(self, "_send_reconcile_at", None)
        if last is not None and (now - last).total_seconds() < send_reconcile.INTERVAL_S:
            return
        self._send_reconcile_at = now
        try:
            send_reconcile.check(self.db, self.cfg)
        except Exception:  # noqa: BLE001 - a tripwire must never break maintenance
            log.exception("send reconciliation failed")

    # ---- task 0015: Agent Harbor's own incidents (same path as selfheal's) ---------------------

    def _worker_incident(self, agent: str) -> None:
        """The always-on mini worker stopped heartbeating: an incident in the Selfheal topic
        (deduped with selfheal's own harbor_worker alerts, which use the same service name)."""
        svc = incidents.WATCHED_WORKERS.get(agent)
        if svc is None:
            return  # the MacBook sleeps; that is not an incident
        p = registry.profile(agent)
        who = agent_label(agent) + (f" (the {p.machine} worker)" if p is not None else "")
        incidents.record_event(
            self.db,
            incidents.harbor_event(
                svc,
                "offline",
                "warning",
                f"Agent Harbor: {agent_label(agent)} stopped responding",
                f"{who} has sent no heartbeat for {self.cfg.heartbeat_timeout_s} s. Tasks it was running "
                "wait as reconciling; nothing is rerun. Selfheal restarts it if it stays down.",
                f"{svc}:offline:{self.db.now()}",
            ),
        )

    def _worker_recovered(self) -> None:
        """Close an 'offline' incident (one this coordinator opened) once the worker is back."""
        for agent, svc in incidents.WATCHED_WORKERS.items():
            inc = incidents.active_incident(self.db, svc)
            if inc is None or inc["kind"] != "offline" or not self.online(agent):
                continue
            incidents.record_event(
                self.db,
                incidents.harbor_event(
                    svc,
                    "recovered",
                    "info",
                    f"Agent Harbor: {agent_label(agent)} is back",
                    f"{agent_label(agent)} is sending heartbeats again.",
                    f"{svc}:recovered:{self.db.now()}",
                ),
            )

    # ---- task commands ------------------------------------------------------------------------

    def _task_line(self, t) -> str:
        ex = [e for e in self.db.executions_for_task(t["task_id"]) if e["fencing_token"] == t["fence"]]
        who = (
            agent_label(ex[-1]["agent_id"])
            if ex
            else (agent_label(t["target_agent"]) if t["target_agent"] else "any worker")
        )
        kind = f"{t['kind']} {t['project']}" if t["kind"] in ("dev", "review") else t["kind"]
        if t["spawned_by"] is not None:
            kind += f" (child of {task_tag(t['spawned_by'])})"
        flag = " (needs you)" if t["needs_attention"] else ""
        prompt = t["prompt"].replace("\n", " ")
        prompt = prompt if len(prompt) <= 60 else prompt[:60] + "…"
        return f"{task_tag(t['task_id'])} {t['status']}{flag} · {kind} · {who} · {prompt}"

    def tasks_text(self, arg: str = "") -> str:
        """/tasks (task 0021): only what is running or queued, in plain words; numbers only for
        work items (dev/review) or tasks that need the owner. '/tasks all': the last 15 as before."""
        if arg.strip().lower() in ("all", "full"):
            return self.tasks_all_text()
        now = self.db.clock()
        open_sql = "FROM task WHERE status NOT IN ('completed','failed','cancelled')"
        rows = self.db.query(f"SELECT * {open_sql} ORDER BY task_id DESC LIMIT 15")  # newest first
        total = self.db.one(f"SELECT COUNT(*) {open_sql}")[0]
        if not rows:
            return pilot_says("Nothing running.")
        lines = []
        for t in rows:
            ex = [e for e in self.db.executions_for_task(t["task_id"]) if e["fencing_token"] == t["fence"]]
            agent = ex[-1]["agent_id"] if ex else t["target_agent"]
            who = agent_label(agent) if agent else "any agent"
            if t["status"] in ("assigned", "running"):
                head, since = "Running", (ex[-1]["leased_at"] if ex else t["created_at"])
            elif t["status"] == "reconciling":
                head, since = "Lost contact", t["created_at"]
            elif t["status"] == "queued":
                head, since = "Queued", t["created_at"]
            else:
                head, since = t["status"].replace("_", " ").capitalize(), t["created_at"]
            if agent and t["status"] == "queued" and not self.online(agent):
                who += " (offline)"
            show = t["needs_attention"] or t["kind"] in SHOW_TASK_KINDS
            num = f" [task {task_tag(t['task_id'])}]" if show else ""
            flag = " needs you" if t["needs_attention"] else ""
            took = ago(since, now).replace(" ago", "").replace("just now", "<1 min")
            lines.append(f"{head}: {who}, '{first_words(t['prompt'])}' ({took}){num}{flag}")
        if total > len(rows):
            lines.append(f"+{total - len(rows)} more")
        return pilot_says("\n".join(lines))

    def tasks_all_text(self) -> str:
        rows = self.db.recent_tasks()
        if not rows:
            return pilot_says("No tasks yet.")
        return pilot_says("Tasks:\n" + "\n".join("- " + self._task_line(t) for t in rows))

    def task_text(self, arg: str) -> str:
        """/task <n>: short (status, agent, when, result or error); '/task <n> full': everything."""
        num, _, mode = arg.strip().partition(" ")
        tid = parse_task_id(num)
        t = self.db.task(tid) if tid is not None else None
        if t is None:
            return pilot_says("Usage: /task <n> [full] (an existing task number).")
        if mode.strip().lower() != "full":
            ex = [e for e in self.db.executions_for_task(t["task_id"]) if e["fencing_token"] == t["fence"]]
            agent = ex[-1]["agent_id"] if ex else t["target_agent"]
            lines = [
                f"{t['status'].replace('_', ' ')} · {agent_label(agent) if agent else 'any agent'} · "
                f"asked {ago(t['created_at'], self.db.clock())}",
                f"Request: {first_words(t['prompt'], 20)}",
            ]
            if t["attention_reason"]:
                lines.append(f"Needs you: {t['attention_reason'][:200]}")
            if t["error"]:
                lines.append(f"Error: {t['error'][:300]}")
            elif t["result"]:
                r = t["result"].strip()
                lines.append("Result: " + (r if len(r) <= 300 else r[:300] + "…"))
            lines.append(f"/task {t['task_id']} full for the details.")
            return pilot_says("\n".join(lines), t["task_id"])
        lines = [
            self._task_line(t),
            f"Created {t['created_at'][:16].replace('T', ' ')} UTC, attempts {t['attempts']}",
        ]
        if t["kind"] == "review":
            lines.append(f"Reviews {t['branch']} at {t['review_sha']} (never by {t['exclude_agent']})")
        if t["kind"] == "dev":
            lines.append(
                f"Project {t['project']}, branch {t['branch']}, base {(t['base_sha'] or '-')[:12]}, "
                f"commit {(t['commit_sha'] or '-')[:12]}"
            )
        if t["attention_reason"]:
            lines.append(f"Attention: {t['attention_reason']}")
        tr = self.db.track(t["track_id"]) if t["kind"] == "review" and t["track_id"] else None
        if tr is not None and tr["state"] == "blocked":  # 0143e: the review-on-hold card's way out
            lines.append(
                "To drop the change instead, on the mini: "
                f'agent-harbor dev abandon {tr["track_id"]} --reason "..."'
            )
        deps = self.db.dependencies_of(t["task_id"])
        if deps:
            lines.append("Depends on: " + ", ".join(f"{task_tag(d['task_id'])} {d['status']}" for d in deps))
        kids = self.db.children_of(t["task_id"])
        if kids:
            lines.append("Child tasks: " + ", ".join(f"{task_tag(k['task_id'])} {k['status']}" for k in kids))
        for e in self.db.executions_for_task(t["task_id"]):
            extra = f", via {e['accepted_via']}" if e["accepted_via"] else ""
            cost = f", ${e['cost_usd']:.3f}" if e["cost_usd"] is not None else ""
            lines.append(
                f"- execution {e['execution_id']} on {agent_label(e['agent_id'])}: {e['status']} "
                f"(fence {e['fencing_token']}{cost}{extra})"
            )
        if t["error"]:
            lines.append(f"Error: {t['error'][:300]}")
        if t["result"]:
            r = t["result"].strip()
            lines.append("Result: " + (r if len(r) <= 500 else r[:500] + "…"))
        return pilot_says("\n".join(lines), t["task_id"])

    def stop_task(self, tid: int, actor: str) -> tuple[bool, str, list[int]]:
        """Cancel one task and its children (one transaction), record the stop on its execution and
        tell the stream hub, so a streaming worker gets 409 on its next post (within ~2 s) and kills
        its process group (task 0134, WP5). Returns (ok, why, cancelled child ids). Used by /stop,
        /cancel, the typed stop words, the draft's stop control and the [Stop] button."""
        kids: list[int] = []
        with self.db.tx():
            ok, why = self.db.cancel_task(tid, actor=actor)
            if ok:
                self.db.mark_stop_requested(tid)
                kids = list(self.collab.cancel_children(tid, actor))
                for k in kids:
                    self.collab.after_final(k)
                self.collab.after_final(tid)
        if ok:
            self.stream_hub.stop_task(tid)
        return ok, why, kids

    def cancel_text(self, arg: str, actor: str) -> str:
        tid = parse_task_id(arg)
        if tid is None:
            return pilot_says("Usage: /stop [n]: the latest request here, or task n.")
        ok, why, kids = self.stop_task(tid, actor)
        if not ok:
            return pilot_says(f"Not cancelled: {why}.", tid if why != "no such task" else None)
        extra = f" Its child tasks {', '.join(task_tag(k) for k in kids)} were cancelled too." if kids else ""
        return pilot_says(
            f"Cancelled ({why}). A worker still running it is stopped at its next "
            f"progress report; any late result is ignored.{extra}",
            tid,
        )

    def stop_text(self, chat_id: int, thread_id: int | None, actor: str, arg: str = "") -> str:
        """/stop (task 0021): cancel the newest unfinished task of THIS chat and topic, no number
        needed. '/stop <n>' (and the old '/cancel <n>') cancels task n wherever it is. Same cancel
        path either way (children too, late results ignored)."""
        if arg.strip():
            return self.cancel_text(arg, actor)
        topic = self.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        t = self.db.latest_open_task(conv["conversation_id"])
        if t is None:
            return pilot_says("Nothing is running or queued here.")
        tid = t["task_id"]
        ex = [e for e in self.db.executions_for_task(tid) if e["fencing_token"] == t["fence"]]
        agent = ex[-1]["agent_id"] if ex else t["target_agent"]
        running = t["status"] in ("assigned", "running", "reconciling")
        ok, why, _ = self.stop_task(tid, actor)
        words = first_words(t["prompt"])
        who = agent_label(agent) if agent else ""
        if not ok:
            return pilot_says(f"Could not stop it: {why}.")
        what = "Stopped" if running else "Dropped the queued request for"
        if agent is None:
            return pilot_says(f'Dropped the queued request: "{words}".')
        return pilot_says(f'{what} {who}: "{words}".')

    def new_conversation_text(
        self, chat_id: int, thread_id: int | None, boundary_message_id: int, actor: str
    ) -> str:
        """/new (task 0021): agents in this topic start fresh (no earlier messages, summaries or
        sessions, and a new working folder on the worker). Nothing is deleted: the history stays
        in the database."""
        topic = self.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        self.db.start_new_conversation(conv["conversation_id"], boundary_message_id, actor=actor)
        keeps = ""
        if topic.key.startswith(PROJECT_PREFIX) or self.db.one(
            "SELECT 1 FROM project_binding WHERE chat_id=? AND message_thread_id=?", (chat_id, thread_id or 0)
        ):
            keeps = " The project stays bound to this topic."
        return pilot_says(f"New conversation: earlier messages here are no longer sent to the agents.{keeps}")

    def retry_text(
        self, arg: str, actor: str, chat_id: int | None = None, thread_id: int | None = None
    ) -> str:
        tid = parse_task_id(arg)
        if tid is None and not arg.strip() and chat_id is not None:
            tid = self._retry_candidate(chat_id, thread_id)  # 0143c: /retry in the task's topic
            if tid is None:
                return pilot_says("Nothing here is waiting to be run again.")
        if tid is None:
            return pilot_says("Usage: /retry <id>")
        # task 0123: a review held for its machine goes back to `reviewing` BEFORE the task is
        # queued, so a fast worker's result always finds the track in review (review fix 3)
        moved = self.review.rereview_before_retry(tid, actor)
        ok, why = self.db.retry_task(tid, actor=actor)
        if not ok:
            if moved:
                self.review.undo_rereview(tid)
            return pilot_says(f"Not retried: {why}.", tid if why != "no such task" else None)
        extra = " The change is back in review." if moved else ""
        return pilot_says(
            f"Queued again ({why}). A late result from the earlier attempt is ignored.{extra}", tid
        )

    def _retry_candidate(self, chat_id: int, thread_id: int | None) -> int | None:
        """0143c: '/retry' with no number: the newest task of this topic that waits for him
        (flagged 'needs you' first), then the newest reconciling, failed or blocked one."""
        # 0143e: read only (no conversation row is created for a topic that never had one); a
        # task flagged "needs you" wins whatever its state; act tasks (his own words run by the
        # engine) are never rerun by a bare /retry
        conv = self.db.one(
            "SELECT conversation_id FROM conversation WHERE chat_id=? AND message_thread_id=?",
            (chat_id, thread_id or 0),
        )
        if conv is None:
            return None
        row = self.db.one(
            "SELECT task_id FROM task WHERE conversation_id=? AND spawned_by IS NULL"
            " AND (capability_class IS NULL OR capability_class<>?)"
            " AND ((needs_attention=1 AND status NOT IN ('completed','cancelled'))"
            " OR status IN ('reconciling','failed','blocked'))"
            " ORDER BY needs_attention DESC, task_id DESC LIMIT 1",
            (conv["conversation_id"], ACT_CLASS),
        )
        return int(row["task_id"]) if row is not None else None

    # ---- command texts ----------------------------------------------------------------------

    def search_text(self, query: str) -> str:
        return self.collab.search_text(query)

    def help_text(self, arg: str = "") -> str:
        return pilot_says(HELP_MORE if arg.strip().lower() in ("more", "all", "full") else HELP_TEXT)

    def status_text(self, backup: str | None = None) -> str:
        """`backup`: the line from `self.local.backup_status_line()` (awaited by the caller with a
        timeout); this method itself never touches the external drive."""
        lines = ["Workers:"]
        for agent_id in KNOWN_AGENTS:
            row = self.db.agent(agent_id)
            if row is None:
                lines.append(f"- {agent_label(agent_id)}: never connected")
                continue
            if self.online(agent_id):
                state = "online"
            else:
                state = "unreachable" if row["status"] == "unreachable" else "offline"
            # read_only: a stale flag older workers still advertise (nothing is read-only since WP2)
            caps = (
                ", ".join(
                    sorted(
                        k
                        for k, v in self.db.capabilities(agent_id).items()
                        if v and k not in ("read_only", "harbor_sudo", "personal_tools")
                    )
                )
                or "chat"
            )
            active = (
                ", ".join(
                    task_tag(t["task_id"]) + (" reconciling" if t["status"] == "reconciling" else "")
                    for t in self.db.active_tasks_for(agent_id)
                )
                or "none"
            )
            lines.append(
                f"- {agent_label(agent_id)}: {state}, last heartbeat {row['last_heartbeat'] or 'never'}, "
                f"claude {claude_text(row)}, can {caps}, active {active}, "
                f"queued {self.db.queued_for(agent_id)}"
            )
        lines.extend(self.chat_lane_lines())
        lines.extend(self.coding_gate_lines())
        lines.extend(self.personal_tools_lines())
        counts = self.db.task_counts()
        summary = ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "no tasks yet"
        lines.append(f"Tasks: {summary}")
        lines.extend(self.local.status_lines(backup))
        return pilot_says("\n".join(lines))

    def chat_lane_lines(self) -> list[str]:
        """Task 0130 (WP1): one line for each lane of a worker (the mini's chat lane)."""
        out = []
        for lane_agent, host in lanes.LANE_HOSTS.items():
            row = self.db.agent(lane_agent)
            if row is None and not lanes.switch_on():
                continue
            with self.db.tx() as c:
                live = lanes.lane_live(c, lane_agent, self.db.clock())
            if row is None:
                state = "not installed (the batch worker serves chat)"
            elif live:
                state = f"online, last heartbeat {row['last_heartbeat']}"
            elif not lanes.switch_on():
                state = "switched off (chat_lane=false; the batch worker serves chat)"
            else:
                state = f"not live since {row['last_heartbeat'] or 'never'} (the batch worker serves chat)"
            active = ", ".join(task_tag(t["task_id"]) for t in self.db.active_tasks_for(lane_agent)) or "none"
            queued = self.db.one(
                "SELECT COUNT(*) FROM task WHERE status='queued' AND lane=?",
                (lanes.LANE_OF_AGENT[lane_agent],),
            )[0]
            out.append(
                f"- {agent_label(host)} chat lane ({lane_agent}): {state}, active {active}, queued {queued}"
            )
        return out

    def coding_gate_lines(self) -> list[str]:
        """/status full: the deploy-ordering check (review 2026-10-27). Each worker that runs
        dev/review checks `sudo -n -u harbor true` at start (worker/coding_gate.py; the coordinator
        itself never starts a process) and reports harbor_sudo open/closed in its capabilities."""
        out = []
        for agent_id in KNOWN_AGENTS:
            state = self.db.capabilities(agent_id).get("harbor_sudo")
            if state == "open":
                out.append(
                    f"⚠️ Coding gate {agent_label(agent_id)}: `sudo -n -u harbor` WORKS (temporary sudoers "
                    "rule still there); its dev and review are forced OFF. Remove it: "
                    "sudo rm /etc/sudoers.d/agent-harbor-temp, then restart the worker."
                )
            elif state == "accepted":  # task 0034: HARBOR_ACCEPT_HARBOR_SUDO=1
                out.append(
                    f"⚠️ Coding gate {agent_label(agent_id)}: `sudo -n -u harbor` WORKS (temporary sudoers "
                    "rule still there); gate open, accepted by setting: its dev and review "
                    "stay ON. Remove the rule as soon as possible: sudo rm /etc/sudoers.d/agent-harbor-temp."
                )
            elif state == "closed":
                out.append(
                    f"Coding gate {agent_label(agent_id)}: `sudo -n -u harbor` refused (checked at start) ✅"
                )
        return out

    def personal_tools_lines(self) -> list[str]:
        """/status full (task 0074): the tools each agent built itself (name, enabled), as its worker
        last reported them. Workers that never reported any are left out."""
        out = []
        for agent_id in KNOWN_AGENTS:
            tools = self.db.capabilities(agent_id).get("personal_tools")
            if not isinstance(tools, list):
                continue
            if not tools:
                out.append(f"Own tools {agent_label(agent_id)}: none")
                continue
            items = ", ".join(
                f"{t.get('name')} ({t.get('kind')}, {'on' if t.get('enabled') else 'off'})"
                for t in tools[:40]
                if isinstance(t, dict)
            )
            more = f" +{len(tools) - 40} more" if len(tools) > 40 else ""
            out.append(f"Own tools {agent_label(agent_id)}: {items}{more}")
        return out

    def note_personal_tools(self, agent_id: str, before, after) -> None:
        """Release 2 review S2: a low-priority Pilot note (the agent's machine topic, not Alerts) when
        a tool or skill the agent built itself is new, changed (its content hash moved) or gone, with a
        short size diff. The first listing a worker ever reports, and entries from a worker too old
        to send a hash, only set the baseline. Never raises (a heartbeat must not fail on it)."""
        try:
            self._note_personal_tools(agent_id, before, after)
        except Exception as e:  # noqa: BLE001
            log.warning("personal tools note failed for %s: %s", agent_id, e)

    def _note_personal_tools(self, agent_id: str, before, after) -> None:
        if not isinstance(before, list) or not isinstance(after, list):
            return
        old = {t.get("name"): t for t in before if isinstance(t, dict)}
        new = {t.get("name"): t for t in after if isinstance(t, dict)}

        def size(t: dict) -> str:
            b = t.get("bytes")
            return f"{t.get('files', '?')} files, " + (f"{b / 1024:.1f} KB" if isinstance(b, int) else "? KB")

        changes = []
        for name, t in new.items():
            o = old.get(name)
            if not t.get("hash"):
                continue
            if o is None:
                changes.append(f"new {name} ({t.get('kind')}, {size(t)})")
            elif o.get("hash") and o["hash"] != t["hash"]:
                changes.append(f"changed {name} ({size(o)} -> {size(t)})")
        changes += [f"removed {name}" for name, o in old.items() if name not in new and o.get("hash")]
        if not changes:
            return
        self.db.audit(
            "coordinator", "personal_tools.change", "ok", entity=f"agent:{agent_id}",
            metadata={"changes": changes[:40]},
        )
        key = next((t.key for t in TOPICS if t.target == agent_id), None)
        row = self.db.any_topic_by_key(key) if key else None
        if row is None:
            log.info("personal tools of %s changed (no topic): %s", agent_id, changes)
            return
        shown = "; ".join(changes[:10]) + (f"; +{len(changes) - 10} more" if len(changes) > 10 else "")
        self.db.enqueue_outbound(
            row["chat_id"],
            row["message_thread_id"],
            pilot_says(
                f"FYI: {agent_label(agent_id)} changed the tools it built itself: {shown}. They load in its "
                "next session without review. /status full lists them."
            ),
            None,
            None,
            "coordinator",
        )

    def status_summary(self, backup: dict | None = None) -> str:
        """/status (task 0021): a phone-sized summary. `backup` is LocalOps.backup_status()."""
        now = self.db.clock()
        lines = []
        for agent_id in KNOWN_AGENTS:
            p = registry.profile(agent_id)
            head = f"{p.emoji} {p.name} ({short_machine(p.machine)})" if p else agent_label(agent_id)
            row = self.db.agent(agent_id)
            if row is None:
                lines.append(f"{head}: never connected")
                continue
            queued = self.db.queued_for(agent_id) if self.online(agent_id) else 0
            if self.online(agent_id):
                running = len(self.db.active_tasks_for(agent_id))
                state = f"online, {running} running" if running else "online, idle"
                if queued:
                    state += f", {queued} queued"
                if not row["claude_version"]:  # task 0133: the worker could not run its claude
                    state += f"; Claude {claude_text(row)}"
            else:
                word = "not answering" if row["status"] == "unreachable" else "offline"
                state = f"{word}, seen {ago(row['last_heartbeat'], now)}"
            lines.append(f"{head}: {state}")
        lines.append(_backup_short(backup))
        lines.append(self._selfheal_line(now))
        return pilot_says("\n".join(lines))

    def _selfheal_line(self, now) -> str:
        """Task 0133 (WP4): open incidents split into still open and verified fixed (selfheal's
        newest OK line, quiet.verified); the old plain count if that check itself fails."""
        try:
            from agent_harbor import quiet

            return quiet.status_line(self.db, now)
        except Exception:  # noqa: BLE001 - /status must always answer
            log.exception("selfheal status split failed")
        n = self.db.one("SELECT COUNT(*) AS n FROM incident WHERE status IN ('open','muted')")["n"]
        if not n:
            return "Selfheal: no open incidents ✅"
        return f"Selfheal: {n} open incident{'s' if n != 1 else ''}, see /selfheal"

    def submit_local(self, chat_id, thread_id, cls_word, body, update_id, telegram_message_id=None):
        """`/local <class> <input>`: a bounded task, routed local or cloud by the model router."""
        return self.local.submit(chat_id, thread_id, cls_word, body, update_id, telegram_message_id)

    def topics_text(self, chat_id: int) -> str:
        rows = self.db.topics(chat_id)
        if not rows:
            return pilot_says("No topics yet. Send /start to create them.")
        lines = ["Topics:"]
        for r in rows:
            if r["topic_key"].startswith(PROJECT_PREFIX):
                target = "development tasks on " + r["topic_key"][len(PROJECT_PREFIX) :]
            else:
                target = agent_label(r["target_agent"]) if r["target_agent"] else "coordinator chooses"
            lines.append(f"- {r['name']} (thread {r['message_thread_id']}): {target}")
        return pilot_says("\n".join(lines))

    def history_text(self, chat_id: int, thread_id: int | None, limit: int = 10) -> str:
        topic = self.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        rows = [
            r
            for r in self.db.history(conv["conversation_id"], limit + 1)
            if not (r["direction"] == "in" and r["text"].startswith("/history"))
        ][-limit:]
        if not rows:
            return pilot_says(f"No history yet in {conv['title']}.")
        lines = [f"Last {len(rows)} messages in {conv['title']}:"]
        for r in rows:
            who = (
                "you"
                if r["direction"] == "in"
                else (agent_label(r["author"]) if r["author"] in AGENT_LABELS else "coordinator")
            )
            text = r["text"] if len(r["text"]) <= 300 else r["text"][:300] + "…"
            lines.append(f"{r['created_at'][:16].replace('T', ' ')} {who}: {text}")
        return pilot_says("\n".join(lines))

    def context_text(self, chat_id: int, thread_id: int | None) -> str:
        topic = self.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        cid = conv["conversation_id"]
        sessions = [s for s in self.db.sessions(cid) if s["status"] == "active"]
        sess = ", ".join(f"{agent_label(s['agent_id'])} {s['session_id']}" for s in sessions) or "none yet"
        target = agent_label(topic.target) if topic.target else f"coordinator chooses ({_MINI} first)"
        lines = [
            f"Conversation {cid}: {conv['title']}",
            f"Target: {target}",
            f"Claude session: {sess}",
            f"Worker directory: ~/agent-workspaces/conversations/{cid}",
            f"Messages stored: {self.db.message_count(cid)}",
        ]
        old = [s for s in self.db.sessions(cid) if s["status"] == "retired"]
        if old:
            lines.append("Earlier sessions (kept): " + ", ".join(s["session_id"] for s in old[-5:]))
        summ = self.db.latest_summary(cid)
        if summ is not None:
            lines.append(
                f"Latest summary {summ['summary_id']} of session {summ['from_session_id']} "
                f"({summ['created_at'][:16].replace('T', ' ')} UTC)"
            )
        prov = self.db.provenance_for_conversation(cid, 10)
        if prov:
            last = prov[0]["execution_id"]
            used = [
                f"{p['source_kind']} {p['source_ref']}" + (f"@{p['revision'][:12]}" if p["revision"] else "")
                for p in reversed(prov)
                if p["execution_id"] == last
            ]
            lines.append(f"Last context (execution {last}): " + "; ".join(used)[:600])
        if topic.key.startswith(PROJECT_PREFIX):
            name = topic.key[len(PROJECT_PREFIX) :]
            lines.append(
                f"Project topic: every message is a development task on {name} "
                f"(worktree ~/agent-workspaces/{name}/worktrees/task-<id>)."
            )
        else:
            lines.append(
                "Chat tasks run with full tool access (audited). /dev <project> <objective> for reviewed "
                "changes."
            )
        return pilot_says("\n".join(lines))
