"""Thin repository over agent.sqlite. One connection, one lock: the coordinator is the single writer.

All timestamps are UTC ISO-8601 strings with a `Z` suffix, which sort lexicographically.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

from agent_harbor.db.memory import MemoryMixin
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.db.repository")

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


TASK_STATES = (
    "draft",
    "queued",
    "assigned",
    "running",
    "waiting_for_dependency",
    "waiting_for_approval",
    "reconciling",
    "blocked",
    "failed",
    "cancelled",
    "completed",
)
FINAL_TASK_STATES = ("completed", "failed", "cancelled")
DEFAULT_TEST_COMMAND = "uv run pytest -q"
TRACK_ACTIVE_STATES = (
    "opening",
    "reviewing",
    "evaluating",
    "awaiting_approval",
    "approved",
    "changes_requested",
    "blocked",
)
_TASK_BRANCH_RE = re.compile(r"task/([0-9]+)-[a-z0-9][a-z0-9-]*")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_TELEGRAM_ACTOR_RE = re.compile(r"telegram:[0-9]{1,20}")


def _check_actor(actor: str) -> None:
    """Human task actions are attributed to the authenticated Telegram sender, never assumed."""
    if not isinstance(actor, str) or not _TELEGRAM_ACTOR_RE.fullmatch(actor):
        raise ValueError("actor must be telegram:<authenticated user id>")


def slugify(text: str, max_len: int = 40) -> str:
    """Branch-safe slug: lowercase ascii words joined by '-' (the gateway accepts only these)."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = slug[:max_len].rstrip("-")
    return slug or "task"


class LeaseRejected(Exception):
    """A progress or completion report does not hold the current lease (stale fencing token)."""


_MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


def _has_lanes(c: sqlite3.Connection) -> bool:
    """Task 0130: the task table has migration 0052's lane/priority (False on an older copy)."""
    return any(r[1] == "lane" for r in c.execute("PRAGMA table_info(task)"))


# task 0132 (WP3, design 3.5): the outbound kind prefixes that name a card's subject
SUBJECT_OF_KIND = {"matter": "matter", "incident": "incident", "attention": "signal", "school": "school"}


def subject_of_kind(kind: str | None) -> tuple[str | None, str | None]:
    """('matter', '12') for kind 'matter:12' (the 0053 backfill rule); (None, None) otherwise."""
    pre, sep, rest = str(kind or "").partition(":")
    if sep and pre in SUBJECT_OF_KIND and rest.isascii() and rest.isdigit():
        return SUBJECT_OF_KIND[pre], rest
    return None, None


def _has_subjects(c: sqlite3.Connection) -> bool:
    """Task 0132: outbound_message has migration 0053's subject columns (False on an older copy)."""
    return any(r[1] == "subject_kind" for r in c.execute("PRAGMA table_info(outbound_message)"))


def _owned(sql: str) -> str:
    """The first projects are registered by the owner: the example ID in the SQL becomes his."""
    return sql.replace("telegram:1000000001", f"telegram:{SETTINGS.telegram_user_id}")


def migration_files() -> list[tuple[int, str, str]]:
    root = resources.files("agent_harbor.db") / "migrations"
    out = []
    for entry in root.iterdir():
        m = _MIGRATION_RE.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.name, _owned(entry.read_text())))
    out.sort()
    versions = [v for v, _, _ in out]
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"migrations must be numbered 0001.. without gaps, found {versions}")
    return out


class Database(MemoryMixin):
    def __init__(self, path: Path | str, clock: Clock = utcnow):
        self.path = str(path)
        self.clock = clock
        self._lock = threading.RLock()
        self._depth = 0  # transaction nesting depth (see tx)
        # task 0130 (WP1): called with the lane of every task committed as queued (the chat lane's
        # long-poll wake, lanes.LaneWaker.notify). Run after COMMIT, outside the lock, never raise.
        self.task_listeners: list = []
        self._after_commit: list = []
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA synchronous=NORMAL")

    # ---- plumbing ---------------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def now(self) -> str:
        return iso(self.clock())

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT under the process lock (single writer).

        Re-entrant on the same thread: a nested tx() joins the outer transaction, so a service
        method can make several repository calls atomic. Never await inside a transaction.
        """
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield self.conn
                finally:
                    self._depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self.conn
            except BaseException:
                self._depth = 0
                self._after_commit.clear()
                self.conn.execute("ROLLBACK")
                raise
            else:
                self._depth = 0
                self.conn.execute("COMMIT")
                pending, self._after_commit = self._after_commit, []
        for fn in pending:  # task 0130: only after a successful outermost COMMIT
            try:
                fn()
            except Exception:  # noqa: BLE001 - a listener never breaks the write that triggered it
                log.exception("after-commit listener failed")

    def after_commit(self, fn) -> None:
        """Task 0143: run `fn` after the outermost COMMIT (now, outside a transaction). A failure is
        logged and never breaks the write that queued it; a ROLLBACK drops it."""
        with self._lock:
            if self._depth:
                self._after_commit.append(fn)
                return
        try:
            fn()
        except Exception:  # noqa: BLE001
            log.exception("after-commit listener failed")

    def wake_lanes(self, *lanes_: str) -> None:
        """Task 0130: tell long-polling workers a task became queued in these lanes (default:
        every lane). Inside a transaction it waits for the COMMIT; outside it runs now."""
        from agent_harbor.lanes import LANES

        targets = lanes_ or LANES

        def fire() -> None:
            for lane in targets:
                for fn in list(self.task_listeners):
                    fn(lane)

        with self._lock:
            if self._depth:
                self._after_commit.append(fire)
                return
        fire()

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.conn.execute(sql, params))

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def migrate(self) -> list[int]:
        """Apply pending numbered migrations, each atomically. Returns the versions applied."""
        applied: list[int] = []
        with self._lock:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migration ("
                " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            done = {r[0] for r in self.conn.execute("SELECT version FROM schema_migration")}
            # Table rebuilds (SQLite cannot alter a CHECK) need foreign keys off; the pragma is a
            # no-op inside a transaction, so it is switched around the whole run and the
            # references are verified before each migration commits.
            self.conn.execute("PRAGMA foreign_keys=OFF")
            try:
                for version, name, sql in migration_files():
                    if version in done:
                        continue
                    script = (
                        "BEGIN IMMEDIATE;\n%s\n;INSERT INTO schema_migration (version, name, applied_at)"
                        " VALUES (%d, '%s', '%s');" % (sql, version, name, self.now())
                    )
                    try:
                        self.conn.executescript(script)
                        bad = self.conn.execute("PRAGMA foreign_key_check").fetchall()
                        if bad:
                            raise RuntimeError(f"migration {name} breaks foreign keys: {bad[:3]}")
                        self.conn.execute("COMMIT")
                    except BaseException:
                        if self.conn.in_transaction:
                            self.conn.execute("ROLLBACK")
                        raise
                    applied.append(version)
            finally:
                self.conn.execute("PRAGMA foreign_keys=ON")
        return applied

    # ---- audit ------------------------------------------------------------------------------

    def audit(
        self,
        actor: str,
        operation: str,
        result: str,
        entity: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO audit_event (ts, actor, operation, entity, result, metadata) VALUES (?,?,?,?,?,?)",
                (
                    self.now(),
                    actor,
                    operation,
                    entity,
                    result,
                    json.dumps(metadata, sort_keys=True) if metadata else None,
                ),
            )

    # ---- telegram updates (dedupe + crash recovery) -------------------------------------------

    def record_update(
        self, update_id: int, kind: str, from_user_id: int | None, chat_id: int | None, payload: str
    ) -> bool:
        """Insert the update. False if this update_id was already seen (duplicate)."""
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO telegram_update (update_id, kind, from_user_id, chat_id, payload,"
                " status, received_at) VALUES (?,?,?,?,?, 'received', ?)",
                (update_id, kind, from_user_id, chat_id, payload, self.now()),
            )
            return cur.rowcount == 1

    def finish_update(self, update_id: int, status: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE telegram_update SET status=?, processed_at=? WHERE update_id=?",
                (status, self.now(), update_id),
            )

    def unfinished_updates(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM telegram_update WHERE status='received' ORDER BY update_id")

    def next_update_offset(self) -> int | None:
        row = self.one("SELECT MAX(update_id) AS m FROM telegram_update")
        return None if row is None or row["m"] is None else row["m"] + 1

    # ---- topics + conversations ---------------------------------------------------------------

    def topics(self, chat_id: int) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM topic WHERE chat_id=? ORDER BY created_at, topic_key", (chat_id,))

    def save_topic(self, chat_id: int, topic_key: str, thread_id: int, name: str, target: str | None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO topic (chat_id, topic_key, message_thread_id, name, target_agent, created_at)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT (chat_id, topic_key) DO UPDATE SET"
                " message_thread_id=excluded.message_thread_id, name=excluded.name,"
                " target_agent=excluded.target_agent",
                (chat_id, topic_key, thread_id, name, target, self.now()),
            )

    def topic_by_thread(self, chat_id: int, thread_id: int | None) -> sqlite3.Row | None:
        if thread_id is None:
            return None
        return self.one("SELECT * FROM topic WHERE chat_id=? AND message_thread_id=?", (chat_id, thread_id))

    def topic_by_key(self, chat_id: int, key: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM topic WHERE chat_id=? AND topic_key=?", (chat_id, key))

    def any_topic_by_key(self, key: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM topic WHERE topic_key=? ORDER BY created_at LIMIT 1", (key,))

    def conversation_for(
        self,
        chat_id: int,
        thread_id: int | None,
        topic_key: str | None,
        title: str,
        preferred_agent: str | None,
    ) -> sqlite3.Row:
        tid = thread_id or 0
        with self.tx() as c:
            now = self.now()
            c.execute(
                "INSERT OR IGNORE INTO conversation (chat_id, message_thread_id, topic_key, title,"
                " preferred_agent, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (chat_id, tid, topic_key, title, preferred_agent, now, now),
            )
            return c.execute(
                "SELECT * FROM conversation WHERE chat_id=? AND message_thread_id=?", (chat_id, tid)
            ).fetchone()

    def start_new_conversation(self, conversation_id: int, boundary_message_id: int, *, actor: str) -> int:
        """/new (task 0021): from now on this topic's agents get no earlier history. Nothing is
        deleted: the floors hide older messages, summaries and the sessions of older tasks from
        the context, and the active Claude sessions are retired (kept, like a rollover). Returns
        how many sessions were retired."""
        with self.tx() as c:
            summ = c.execute(
                "SELECT COALESCE(MAX(summary_id), 0) FROM conversation_summary WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
            task = c.execute("SELECT COALESCE(MAX(task_id), 0) FROM task").fetchone()[0]
            c.execute(
                "UPDATE conversation SET context_floor_message_id=?, context_floor_summary_id=?,"
                " context_floor_task_id=?, updated_at=? WHERE conversation_id=?",
                (boundary_message_id, summ, task, self.now(), conversation_id),
            )
            cur = c.execute(
                "UPDATE session SET status='retired', retired_reason='new conversation (/new)'"
                " WHERE conversation_id=? AND status='active'",
                (conversation_id,),
            )
            self.audit(
                actor,
                "conversation.new",
                "ok",
                entity=f"conversation:{conversation_id}",
                metadata={"message_floor": boundary_message_id, "summary_floor": summ, "task_floor": task},
            )
            return cur.rowcount

    def latest_open_task(self, conversation_id: int) -> sqlite3.Row | None:
        """/stop (task 0021): the newest top-level task of this conversation that is not finished.
        Only tasks the owner asked for: review tasks and the pipeline's follow-ups (fix/sync dev
        tasks with a parent_task_id, review.py) are never picked, nor children (spawned_by)."""
        return self.one(
            "SELECT * FROM task WHERE conversation_id=? AND status NOT IN ('completed','failed','cancelled')"
            " AND spawned_by IS NULL AND parent_task_id IS NULL AND kind != 'review'"
            " ORDER BY task_id DESC LIMIT 1",
            (conversation_id,),
        )

    def move_topic(self, chat_id: int, old_thread: int, new_thread: int) -> None:
        """A bot topic was recreated in Telegram under a new thread id (task 0021): repoint every
        row that names the old id, so routing, history, incidents, project bindings and unsent
        messages all follow it."""
        with self.tx() as c:
            c.execute(
                "UPDATE topic SET message_thread_id=? WHERE chat_id=? AND message_thread_id=?",
                (new_thread, chat_id, old_thread),
            )
            c.execute(
                "UPDATE OR IGNORE conversation SET message_thread_id=? WHERE chat_id=? AND message_thread_id=?",
                (new_thread, chat_id, old_thread),
            )
            c.execute(
                "UPDATE project_binding SET message_thread_id=? WHERE chat_id=? AND message_thread_id=?",
                (new_thread, chat_id, old_thread),
            )
            c.execute(
                "UPDATE incident SET message_thread_id=? WHERE chat_id=? AND message_thread_id=?",
                (new_thread, chat_id, old_thread),
            )
            c.execute(
                "UPDATE incident SET own_thread_id=? WHERE chat_id=? AND own_thread_id=?",
                (new_thread, chat_id, old_thread),
            )
            c.execute(
                "UPDATE outbound_message SET message_thread_id=? WHERE chat_id=? AND message_thread_id=?"
                " AND status IN ('pending','sending')",
                (new_thread, chat_id, old_thread),
            )

    def set_outbound_thread(self, outbound_id: int, thread_id: int | None) -> None:
        with self.tx() as c:
            c.execute("UPDATE outbound_message SET message_thread_id=? WHERE id=?", (thread_id, outbound_id))

    def conversation(self, conversation_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM conversation WHERE conversation_id=?", (conversation_id,))

    def conversations(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM conversation ORDER BY conversation_id")

    # ---- messages ---------------------------------------------------------------------------

    def add_message(
        self,
        conversation_id: int,
        direction: str,
        author: str,
        text: str,
        task_id: int | None = None,
        telegram_message_id: int | None = None,
    ) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO message (conversation_id, direction, author, task_id, text, telegram_message_id,"
                " created_at) VALUES (?,?,?,?,?,?,?)",
                (conversation_id, direction, author, task_id, text, telegram_message_id, self.now()),
            )
            c.execute(
                "UPDATE conversation SET updated_at=? WHERE conversation_id=?", (self.now(), conversation_id)
            )
            return int(cur.lastrowid)

    def link_message_task(self, message_id: int, task_id: int) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE message SET task_id=? WHERE message_id=? AND task_id IS NULL", (task_id, message_id)
            )

    def inbound_message_exists(self, conversation_id: int, telegram_message_id: int | None) -> bool:
        if telegram_message_id is None:
            return False
        return (
            self.one(
                "SELECT 1 FROM message WHERE conversation_id=? AND direction='in' AND telegram_message_id=?",
                (conversation_id, telegram_message_id),
            )
            is not None
        )

    def history(self, conversation_id: int, limit: int = 10) -> list[sqlite3.Row]:
        rows = self.query(
            "SELECT * FROM message WHERE conversation_id=? ORDER BY message_id DESC LIMIT ?",
            (conversation_id, limit),
        )
        return list(reversed(rows))

    def message_count(self, conversation_id: int) -> int:
        row = self.one("SELECT COUNT(*) AS n FROM message WHERE conversation_id=?", (conversation_id,))
        return int(row["n"]) if row else 0

    # ---- sessions ---------------------------------------------------------------------------

    def active_session(self, conversation_id: int, agent_id: str) -> sqlite3.Row | None:
        return self.one(
            "SELECT * FROM session WHERE conversation_id=? AND agent_id=? AND status='active'",
            (conversation_id, agent_id),
        )

    def sessions(self, conversation_id: int) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM session WHERE conversation_id=? ORDER BY id", (conversation_id,))

    def _store_session(
        self,
        c: sqlite3.Connection,
        conversation_id: int,
        agent_id: str,
        session_id: str,
        model: str | None,
        *,
        num_turns: int | None = None,
        context_tokens: int | None = None,
        summary_id: int | None = None,
        rollover_turns: int | None = None,
        rollover_tokens: int | None = None,
    ) -> None:
        """Record the session a chat run used. A different id than the active one retires the
        active row (kept, never deleted) and links the new one to it (`previous_session_id`; with
        `summary_id` when it was seeded by a rollover summary). Usage from the JSON result is
        accumulated; past either threshold the session is flagged for rollover on its next run."""
        now = self.now()
        turns, tokens = int(num_turns or 0), int(context_tokens or 0)
        cur = c.execute(
            "SELECT * FROM session WHERE conversation_id=? AND agent_id=? AND status='active'",
            (conversation_id, agent_id),
        ).fetchone()
        if cur is not None and cur["session_id"] == session_id:
            turns += int(cur["turns_total"] or 0)
            c.execute(
                "UPDATE session SET last_used_at=?, turns_total=?, context_tokens=? WHERE id=?",
                (now, turns, tokens, cur["id"]),
            )
            sid = cur["id"]
        else:
            if cur is not None:  # keep the old id, retired, and link the new session to it
                c.execute(
                    "UPDATE session SET status='retired', retired_reason=? WHERE id=?",
                    ("rollover" if summary_id else "replaced", cur["id"]),
                )
            ins = c.execute(
                "INSERT INTO session (session_id, conversation_id, agent_id, model, status, started_at,"
                " last_used_at, turns_total, context_tokens, previous_session_id, summary_id)"
                " VALUES (?,?,?,?, 'active', ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    conversation_id,
                    agent_id,
                    model,
                    now,
                    now,
                    turns,
                    tokens,
                    cur["session_id"] if cur is not None else None,
                    summary_id,
                ),
            )
            sid = ins.lastrowid
        over = (rollover_turns is not None and turns >= rollover_turns) or (
            rollover_tokens is not None and tokens >= rollover_tokens
        )
        c.execute("UPDATE session SET needs_rollover=? WHERE id=?", (1 if over else 0, sid))

    # ---- projects (registered by the owner; dev tasks only for these) ----------------------------

    def projects(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM project ORDER BY name")

    def project(self, name: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM project WHERE name=?", (name,))

    def register_project(
        self,
        name: str,
        gateway_repo: str,
        default_branch: str = "main",
        allowed_paths: list[str] | None = None,
        registered_by: str = f"telegram:{SETTINGS.telegram_user_id}",
        test_command: str = DEFAULT_TEST_COMMAND,
        home_agent: str | None = "mini-worker",
    ) -> None:
        if not test_command.strip() or len(test_command) > 500 or "\n" in test_command:
            raise ValueError("test command must be one line")
        if not _NAME_RE.fullmatch(name) or not _NAME_RE.fullmatch(gateway_repo):
            raise ValueError("project and repo names are lowercase ascii [a-z0-9._-]")
        if not _BRANCH_RE.fullmatch(default_branch):
            raise ValueError("invalid default branch name")
        with self.tx() as c:
            c.execute(
                "INSERT INTO project (name, gateway_repo, default_branch, allowed_paths, registered_by,"
                " created_at, test_command, home_agent) VALUES (?,?,?,?,?,?,?,?)",
                (
                    name,
                    gateway_repo,
                    default_branch,
                    json.dumps(allowed_paths or ["*"]),
                    registered_by,
                    self.now(),
                    test_command,
                    home_agent,
                ),
            )

    def set_test_command(self, name: str, test_command: str) -> None:
        if not test_command.strip() or len(test_command) > 500 or "\n" in test_command:
            raise ValueError("test command must be one line")
        with self.tx() as c:
            c.execute("UPDATE project SET test_command=? WHERE name=?", (test_command, name))

    def set_home_agent(self, name: str, agent_id: str | None) -> None:
        """The default author of dev tasks on this project (the other worker reviews)."""
        with self.tx() as c:
            c.execute("UPDATE project SET home_agent=? WHERE name=?", (agent_id, name))

    # ---- tasks ------------------------------------------------------------------------------

    def create_task(
        self,
        conversation_id: int,
        prompt: str,
        target_agent: str | None,
        source_update_id: int | None = None,
        kind: str = "chat",
        project: str | None = None,
        *,
        branch: str | None = None,
        exclude_agent: str | None = None,
        track_id: int | None = None,
        review_sha: str | None = None,
        parent_task_id: int | None = None,
        sync_main: bool = False,
        capability_class: str | None = None,
        route: str | None = None,
        local_model: str | None = None,
        route_reason: str | None = None,
        escalated_from: int | None = None,
        lane: str = "batch",
        priority: int = 10,
    ) -> int:
        # task 0130 (0052): lane 'chat' = a turn the owner waits for (priority 0); 'batch' = the rest
        if lane not in ("batch", "chat"):
            raise ValueError("unknown task lane")
        if kind in ("dev", "review") and (project is None or self.project(project) is None):
            raise ValueError("dev and review tasks need a registered project")
        if kind == "review" and (not branch or not review_sha or not exclude_agent):
            raise ValueError("a review task needs the branch, the exact sha and the author to exclude")
        if target_agent is not None and target_agent == exclude_agent:
            raise ValueError("a task cannot target the agent it excludes")
        if kind not in ("chat", "dev", "review", "plan", "local"):
            raise ValueError("unknown task kind")
        if kind == "local":
            if route not in ("local", "cloud") or not capability_class:
                raise ValueError("a local task needs a capability class and a route")
            if route == "local" and (not local_model or target_agent is None):
                raise ValueError("a local route needs the model and the worker that hosts it")
        elif route is not None:
            raise ValueError("only local tasks carry a route")  # write/dev/review never go local
        # who may lease it: a local route needs a worker with local models; the cloud route of a
        # bounded task runs like chat (Claude) on any worker
        capability = kind
        if kind == "local":
            capability = "local" if route == "local" else "chat"
        with self.tx() as c:
            now = self.now()
            cur = c.execute(
                "INSERT INTO task (conversation_id, kind, prompt, target_agent, required_capability, status,"
                " source_update_id, project, branch, exclude_agent, track_id, review_sha, parent_task_id,"
                " sync_main, created_at, updated_at, capability_class, route, local_model, route_reason,"
                " escalated_from) VALUES (?,?,?,?,?, 'queued', ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    conversation_id,
                    kind,
                    prompt,
                    target_agent,
                    capability,
                    source_update_id,
                    project,
                    branch,
                    exclude_agent,
                    track_id,
                    review_sha,
                    parent_task_id,
                    1 if sync_main else 0,
                    now,
                    now,
                    capability_class,
                    route,
                    local_model,
                    route_reason,
                    escalated_from,
                ),
            )
            tid = int(cur.lastrowid)
            # the column defaults need no write (and a database copy older than 0052 keeps working)
            if (lane, int(priority)) != ("batch", 10) and _has_lanes(c):
                c.execute("UPDATE task SET lane=?, priority=? WHERE task_id=?", (lane, int(priority), tid))
            self.wake_lanes(lane)  # task 0130: after the COMMIT
            if kind == "dev" and branch is None:
                c.execute(
                    "UPDATE task SET branch=? WHERE task_id=?", (f"task/{tid:04d}-{slugify(prompt)}", tid)
                )
            return tid

    def usage_by_day(self, days: int = 7) -> list[sqlite3.Row]:
        """Recorded executions per UTC day and worker: runs, cost, local runs, escalations.
        Local vs cloud comes from task.route (set by the coordinator's router), never from the
        worker's own report (execution.reported_route is diagnostics only)."""
        since = iso(self.clock() - timedelta(days=days))
        return self.query(
            "SELECT substr(COALESCE(e.ended_at, e.leased_at), 1, 10) AS day, e.agent_id AS agent_id,"
            " COUNT(*) AS runs, COALESCE(SUM(e.cost_usd), 0) AS cost_usd,"
            " SUM(CASE WHEN t.route='local' THEN 1 ELSE 0 END) AS local_runs,"
            " SUM(CASE WHEN t.route='local' AND e.status='failed' THEN 1 ELSE 0 END) AS local_failed,"
            " SUM(CASE WHEN e.status='failed' THEN 1 ELSE 0 END) AS failed,"
            " COALESCE(SUM(e.duration_ms), 0) AS duration_ms"
            " FROM execution e JOIN task t ON t.task_id = e.task_id"
            " WHERE COALESCE(e.ended_at, e.leased_at) >= ?"
            " AND e.status IN ('completed', 'failed')"
            " GROUP BY day, e.agent_id ORDER BY day DESC, e.agent_id",
            (since,),
        )

    def queue_depth(self) -> dict[str, int]:
        rows = self.query(
            "SELECT COALESCE(target_agent, 'any') AS who, COUNT(*) AS n FROM task WHERE status='queued'"
            " GROUP BY who"
        )
        return {r["who"]: int(r["n"]) for r in rows}

    def schema_version(self) -> int:
        row = self.one("SELECT MAX(version) AS v FROM schema_migration")
        return int(row["v"] or 0) if row else 0

    def task_for_update(self, update_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM task WHERE source_update_id=?", (update_id,))

    def task(self, task_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM task WHERE task_id=?", (task_id,))

    def execution(self, execution_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM execution WHERE execution_id=?", (execution_id,))

    def executions_for_task(self, task_id: int) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM execution WHERE task_id=? ORDER BY execution_id", (task_id,))

    def recent_tasks(self, limit: int = 15) -> list[sqlite3.Row]:
        """Unfinished tasks first (oldest first), then the most recent finished ones."""
        open_rows = self.query(
            "SELECT * FROM task WHERE status NOT IN ('completed','failed','cancelled') ORDER BY task_id"
            " LIMIT ?",
            (limit,),
        )
        rest = max(0, limit - len(open_rows))
        done = self.query(
            "SELECT * FROM task WHERE status IN ('completed','failed','cancelled') ORDER BY task_id DESC"
            " LIMIT ?",
            (min(rest, 5),),
        )
        return open_rows + done

    def task_counts(self) -> dict[str, int]:
        return {
            r["status"]: r["n"] for r in self.query("SELECT status, COUNT(*) AS n FROM task GROUP BY status")
        }

    def active_tasks_for(self, agent_id: str) -> list[sqlite3.Row]:
        return self.query(
            "SELECT t.* FROM task t JOIN execution e ON e.task_id=t.task_id AND e.fencing_token=t.fence"
            " WHERE t.status IN ('assigned','running','reconciling') AND e.agent_id=? ORDER BY t.task_id",
            (agent_id,),
        )

    def queued_for(self, agent_id: str) -> int:
        row = self.one(
            "SELECT COUNT(*) AS n FROM task WHERE status='queued' AND"
            " (target_agent=? OR target_agent IS NULL)",
            (agent_id,),
        )
        return int(row["n"]) if row else 0

    # ---- workers ----------------------------------------------------------------------------

    def register_agent(
        self,
        agent_id: str,
        display_name: str,
        hostname: str | None,
        platform: str | None,
        protocol_version: int,
        claude_version: str | None,
        capabilities: dict,
    ) -> None:
        with self.tx() as c:
            now = self.now()
            c.execute(
                "INSERT INTO agent (agent_id, display_name, hostname, platform, protocol_version, claude_version,"
                " capabilities, status, registered_at, last_heartbeat) VALUES (?,?,?,?,?,?,?, 'online', ?, ?)"
                " ON CONFLICT (agent_id) DO UPDATE SET hostname=excluded.hostname, platform=excluded.platform,"
                " protocol_version=excluded.protocol_version, claude_version=excluded.claude_version,"
                " capabilities=excluded.capabilities, status='online', registered_at=excluded.registered_at,"
                " last_heartbeat=excluded.last_heartbeat, unreachable_since=NULL",
                (
                    agent_id,
                    display_name,
                    hostname,
                    platform,
                    protocol_version,
                    claude_version,
                    json.dumps(capabilities, sort_keys=True),
                    now,
                    now,
                ),
            )

    def heartbeat(self, agent_id: str, claude_version: str | None = None) -> bool:
        with self.tx() as c:
            cur = c.execute(
                "UPDATE agent SET last_heartbeat=?, status='online', unreachable_since=NULL,"
                " claude_version=COALESCE(?, claude_version) WHERE agent_id=?",
                (self.now(), claude_version, agent_id),
            )
            return cur.rowcount == 1

    def agents(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM agent ORDER BY agent_id")

    def agent(self, agent_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM agent WHERE agent_id=?", (agent_id,))

    def set_capability(self, agent_id: str, key: str, value) -> None:
        """Task 0074: update one key of a registered worker's capabilities (heartbeat reports)."""
        with self.tx() as c:
            row = c.execute("SELECT capabilities FROM agent WHERE agent_id=?", (agent_id,)).fetchone()
            if row is None:
                return
            try:
                caps = json.loads(row["capabilities"] or "{}")
            except ValueError:
                caps = {}
            if not isinstance(caps, dict):
                caps = {}
            caps[key] = value
            c.execute(
                "UPDATE agent SET capabilities=? WHERE agent_id=?", (json.dumps(caps, sort_keys=True), agent_id)
            )

    def capabilities(self, agent_id: str) -> dict:
        row = self.agent(agent_id)
        try:
            caps = json.loads(row["capabilities"] or "{}") if row is not None else {}
        except ValueError:
            caps = {}
        return caps if isinstance(caps, dict) else {}

    def has_capability(self, agent_id: str, capability: str) -> bool:
        """'chat' (read-only conversation) is the baseline every registered worker has."""
        if self.agent(agent_id) is None:
            return False
        return capability == "chat" or bool(self.capabilities(agent_id).get(capability))

    def is_online(self, agent_id: str, timeout_s: int) -> bool:
        row = self.agent(agent_id)
        if row is None or not row["last_heartbeat"]:
            return False
        return self.clock() - parse_iso(row["last_heartbeat"]) <= timedelta(seconds=timeout_s)

    def mark_stale_agents_unreachable(self, timeout_s: int) -> list[tuple[str, list[int]]]:
        """Missed-heartbeat threshold passed: the worker is `unreachable` (never `failed`), and every
        task it holds goes `reconciling`. Nothing is requeued: the worker may still be running it."""
        cutoff = iso(self.clock() - timedelta(seconds=timeout_s))
        out: list[tuple[str, list[int]]] = []
        with self.tx() as c:
            rows = c.execute(
                "SELECT agent_id FROM agent WHERE status='online' AND last_heartbeat < ?", (cutoff,)
            ).fetchall()
            now = self.now()
            for r in rows:
                agent = r["agent_id"]
                c.execute(
                    "UPDATE agent SET status='unreachable', unreachable_since=? WHERE agent_id=?",
                    (now, agent),
                )
                held = c.execute(
                    "SELECT e.execution_id, e.task_id FROM execution e JOIN task t ON t.task_id=e.task_id"
                    " AND t.fence=e.fencing_token WHERE e.agent_id=? AND e.status IN ('leased','running')"
                    " AND t.status IN ('assigned','running')",
                    (agent,),
                ).fetchall()
                for h in held:
                    self._to_reconciling(c, h["execution_id"], h["task_id"], f"worker {agent} unreachable")
                out.append((agent, [h["task_id"] for h in held]))
        return out

    # ---- leases (time-limited, fenced) and reconciliation ----------------------------------------

    def _to_reconciling(self, c: sqlite3.Connection, execution_id: int, task_id: int, reason: str) -> None:
        now = self.now()
        c.execute("UPDATE execution SET status='reconciling' WHERE execution_id=?", (execution_id,))
        c.execute(
            "UPDATE task SET status='reconciling', reconciling_since=COALESCE(reconciling_since, ?),"
            " updated_at=? WHERE task_id=? AND status IN ('assigned','running')",
            (now, now, task_id),
        )
        self.audit(
            "coordinator",
            "task.reconciling",
            "ok",
            entity=f"task:{task_id}",
            metadata={"execution_id": execution_id, "reason": reason},
        )

    def _reconcile_overdue(self, c: sqlite3.Connection) -> list[int]:
        """Overdue leases: the current execution goes `reconciling` (its fence stays valid, so the
        worker can still report or resume); a non-current one is simply `expired`."""
        now = self.now()
        rows = c.execute(
            "SELECT e.execution_id, e.task_id, e.fencing_token, t.fence FROM execution e"
            " JOIN task t ON t.task_id=e.task_id"
            " WHERE e.status IN ('leased','running') AND e.lease_expires_at < ?",
            (now,),
        ).fetchall()
        out: list[int] = []
        for r in rows:
            if r["fencing_token"] != r["fence"]:
                c.execute(
                    "UPDATE execution SET status='expired', ended_at=? WHERE execution_id=?",
                    (now, r["execution_id"]),
                )
                continue
            self._to_reconciling(c, r["execution_id"], r["task_id"], "lease expired")
            out.append(r["task_id"])
        return out

    def reconcile_overdue(self) -> list[int]:
        with self.tx() as c:
            return self._reconcile_overdue(c)

    # Phase 1 name, kept for callers and tests: overdue leases no longer requeue anything.
    expire_leases = reconcile_overdue

    def replay_required(self, agent_id: str) -> bool:
        """The worker must replay its journal before it gets a new lease: it holds a reconciling
        execution its journal has not accounted for yet."""
        return (
            self.one(
                "SELECT 1 FROM execution WHERE agent_id=? AND status='reconciling' AND replayed_at IS NULL",
                (agent_id,),
            )
            is not None
        )

    def lease_next(self, agent_id: str, lease_seconds: int) -> dict | None:
        """Atomically lease the queued task this agent may run first (its own target, or an
        untargeted task whose required capability it has), by priority then age. Returns the lease
        or None.

        Task 0130 (WP1, lanes.py): a lane agent (`mini-chat`) leases only its lane's tasks, also
        those targeted at its host (`mini-worker`). The host leases its lane's tasks (also those
        targeted at the lane agent, e.g. an answered question it parked) only while the lane is
        not live. Two chat-lane turns of one conversation never run at once (same Claude session)."""
        from agent_harbor import lanes

        with self.tx() as c:
            self._reconcile_overdue(c)
            host = lanes.host_of(agent_id)
            own_lane = lanes.LANE_OF_AGENT.get(agent_id)
            targets = [agent_id] + ([host] if host != agent_id else []) + list(lanes.lane_agents_of(agent_id))
            marks = ",".join("?" * len(targets))
            if not _has_lanes(c):  # a database copy older than 0052 (tests of old migrations): FIFO
                candidates = c.execute(
                    f"SELECT *, 'batch' AS lane FROM task WHERE status='queued' AND (target_agent IN ({marks})"
                    " OR target_agent IS NULL) ORDER BY task_id",
                    tuple(targets),
                ).fetchall() if own_lane is None else []
            elif own_lane is not None:
                lanes.release(self, agent_id)  # asking for work again ends a memory hold
                candidates = c.execute(
                    f"SELECT * FROM task WHERE status='queued' AND lane=? AND (target_agent IN ({marks})"
                    " OR target_agent IS NULL) ORDER BY priority, task_id",
                    (own_lane, *targets),
                ).fetchall()
            else:
                now_dt = self.clock()
                # lanes this agent hosts and that are live right now: their tasks are not ours
                served = {
                    lanes.LANE_OF_AGENT[a]
                    for a in lanes.lane_agents_of(agent_id)
                    if lanes.lane_live(c, a, now_dt)
                }
                candidates = [
                    r
                    for r in c.execute(
                        f"SELECT * FROM task WHERE status='queued' AND (target_agent IN ({marks})"
                        " OR target_agent IS NULL) ORDER BY priority, task_id",
                        tuple(targets),
                    ).fetchall()
                    if r["lane"] not in served
                ]
            t, ob, eng = None, None, None
            busy: set[int] | None = None
            for r in candidates:
                if r["exclude_agent"] in (agent_id, host) or not self.has_capability(
                    agent_id, r["required_capability"]
                ):
                    continue
                if r["lane"] == lanes.CHAT:
                    if busy is None:  # conversations with a chat-lane turn running now
                        busy = {
                            int(x[0])
                            for x in c.execute(
                                "SELECT DISTINCT conversation_id FROM task WHERE lane=? AND status IN"
                                " ('assigned','running','reconciling')",
                                (lanes.CHAT,),
                            )
                        }
                    if int(r["conversation_id"]) in busy:
                        continue
                if r["required_capability"] == "onboard":  # task 0039: folder onboarding step
                    from agent_harbor.coordinator.folder_onboard import onboard_lease

                    ob = onboard_lease(c, r["task_id"])
                    if ob is None:
                        # Its onboarding attempt is gone or moved on: never lease it as a plain
                        # chat running in the folder (review fix 4). Cancel it and look further.
                        c.execute(
                            "UPDATE task SET status='cancelled', error=?, updated_at=? WHERE task_id=?",
                            ("onboarding step without a live onboarding attempt", iso(self.clock()), r["task_id"]),
                        )
                        continue
                # task 0077: `agent-harbor awareness preview` step (result to a file, never Telegram)
                if r["capability_class"] == "awareness_preview":
                    from agent_harbor.awareness.preview import preview_lease

                    # review round 1 (finding 5): an owner module's lease bug cancels only that
                    # step (its partial writes rolled back); the worker goes on leasing others
                    c.execute("SAVEPOINT preview_lease")
                    try:
                        eng = preview_lease(c, r, now=self.clock())
                    except Exception:  # noqa: BLE001
                        c.execute("ROLLBACK TO preview_lease")
                        log.exception("preview step %s: lease data failed; cancelled", r["task_id"])
                        eng, why = None, "preview step lease failed"
                    else:
                        why = "preview step without a valid spec"
                    c.execute("RELEASE preview_lease")
                    if eng is None:  # malformed or unknown kind: never run it as a plain chat
                        c.execute(
                            "UPDATE task SET status='cancelled', error=?, updated_at=? WHERE task_id=?",
                            (why, iso(self.clock()), r["task_id"]),
                        )
                        continue
                # task 0089 (A2c): list routing step (one routed reminder, harbor-mac, no model)
                elif r["capability_class"] == "list_routing":
                    from agent_harbor.awareness.list_routing import lease as list_routing_lease

                    eng = list_routing_lease(c, r, now=self.clock())
                    if eng is None:  # its action is gone or moved on: never run it as a plain chat
                        c.execute(
                            "UPDATE task SET status='cancelled', error=?, updated_at=? WHERE task_id=?",
                            ("list routing step without a live action", iso(self.clock()), r["task_id"]),
                        )
                        continue
                # task 0049 (W15): email path step; task 0054 (W20): web job step (engine_web)
                elif r["required_capability"] in ("engine_email", "engine_web"):
                    from agent_harbor.engine.email_path import engine_lease

                    eng = engine_lease(c, r, now=self.clock())
                    if eng is None:  # no live engine row: never run it as a plain chat
                        c.execute(
                            "UPDATE task SET status='cancelled', error=?, updated_at=? WHERE task_id=?",
                            ("engine task without a live engine row", iso(self.clock()), r["task_id"]),
                        )
                        continue
                t = r
                break
            if t is None:
                return None
            now_dt = self.clock()
            now, expires = iso(now_dt), iso(now_dt + timedelta(seconds=lease_seconds))
            fence = t["fence"] + 1
            attempt = t["attempts"] + 1
            c.execute(
                "UPDATE task SET status='assigned', fence=?, attempts=?, reconciling_since=NULL,"
                " needs_attention=0, attention_reason=NULL, attention_notified_at=NULL, updated_at=?"
                " WHERE task_id=?",
                (fence, attempt, now, t["task_id"]),
            )
            resume, rollover = None, None
            if t["kind"] == "chat":
                s = c.execute(
                    "SELECT session_id, needs_rollover FROM session WHERE conversation_id=? AND agent_id=?"
                    " AND status='active'",
                    (t["conversation_id"], host),  # task 0130: the chat lane shares Shelly's sessions
                ).fetchone()
                resume = s["session_id"] if s else None
                if s is not None and s["needs_rollover"]:
                    rollover = {"from_session_id": s["session_id"]}
            cur = c.execute(
                "INSERT INTO execution (task_id, agent_id, fencing_token, attempt, status, leased_at,"
                " lease_expires_at, resume_session_id, branch) VALUES (?,?,?,?, 'leased', ?, ?, ?, ?)",
                (t["task_id"], agent_id, fence, attempt, now, expires, resume, t["branch"]),
            )
            eid = int(cur.lastrowid)
            conv = c.execute(
                "SELECT * FROM conversation WHERE conversation_id=?", (t["conversation_id"],)
            ).fetchone()
            lease = {
                "execution_id": eid,
                "task_id": t["task_id"],
                "agent_id": agent_id,
                "fencing_token": fence,
                "attempt": attempt,
                "idempotency_key": f"{eid}:{fence}",
                "lease_expires_at": expires,
                "kind": t["kind"],
                "prompt": t["prompt"],
                "conversation_id": t["conversation_id"],
                # /new marker (task 0021 review): the worker keys its working folder on it, so a
                # new conversation does not inherit files or auto-memory from the old folder
                "conversation_reset": int(conv["context_floor_message_id"] or 0),
                "conversation_title": conv["title"],
                "session_id": resume,
                # raw, topic-scoped materials for the worker's context builder (Phase 4)
                "context": self.lease_context(c, t, agent_id),
            }
            if rollover is not None:
                lease["rollover"] = rollover
            if t["kind"] == "chat":  # task 0033: an answered Ask-the owner question resumes here
                from agent_harbor.ask import apply_resume

                apply_resume(c, t, lease)
            if t["kind"] == "chat":  # WP4: a project-bound topic runs in that project's directory
                from agent_harbor.project_topics import workdir_for_conversation

                wd = workdir_for_conversation(c, conv)
                if wd is not None and wd["machine"] == host:  # task 0130: the lane runs on its host
                    lease["workdir"] = wd
            if t["kind"] == "chat" and eng is None:
                # task 0070: the person's compact profile for chat/act sessions in his own chat
                # (never for engine steps, dev, review or plan sessions)
                from agent_harbor.profile import lease_text

                ptext = lease_text(c, conv["chat_id"])
                if ptext:
                    lease["profile"] = ptext
                # task 0079 (A2): the awareness brief for chat / act sessions in the person's own
                # chat, every agent alike (Shelly and Inky); provenance and use counts recorded here
                from agent_harbor.awareness.brief import lease_brief

                aw = lease_brief(c, t, conv, agent_id=agent_id, execution_id=eid, now=now_dt)
                if aw:
                    lease["awareness"] = aw
            if eng is not None and eng.get("mode") == "preview" and eng.get("kind") == "brief":
                # task 0079: `awareness preview brief --task-kind K` shows what K would get now
                # (task 0116: triage adds the sender notes of the scope's latest batch)
                from agent_harbor.engine.triage_brief import preview_brief_text

                eng["awareness"] = preview_brief_text(c, eng, agent_id=agent_id, now=now_dt) or "(no brief)"
            elif eng is not None and eng.get("mode") == "web" and eng.get("kind") == "run":
                # task 0079: a `run` job step gets the run variant; A5 places it in the web prompt
                from agent_harbor.awareness.brief import run_brief

                aw = run_brief(c, eng, task=t, agent_id=agent_id, execution_id=eid, now=now_dt)
                if aw:
                    eng["awareness"] = aw
            # task 0085 (A4b): his access/autonomy/tools settings in force, with their hash
            from agent_harbor.awareness.access import LEASE_KEY, lease_snapshot

            snap = lease_snapshot(c, t, conv)
            if snap is not None:
                lease[LEASE_KEY] = snap
            if eng is None:  # task 0100 (F1): turn limit per kind from his settings, open failures
                from agent_harbor.failures import lease_fields

                lease.update(lease_fields(c, t, conv))
            if t["required_capability"] is not None:
                lease["required_capability"] = t["required_capability"]
            if ob is not None:  # task 0039: folder onboarding step (checked above)
                lease["onboard"] = ob
            if eng is not None:  # task 0049 (W15): email path step (checked above)
                lease["engine"] = eng
            if t["spawned_by"] is not None:
                lease["spawned_by"] = t["spawned_by"]
            if t["kind"] == "local":
                lease["local"] = {
                    "class": t["capability_class"],
                    "route": t["route"],
                    "model": t["local_model"],
                }
                if t["escalated_from"] is not None:
                    lease["local"]["escalated_from"] = t["escalated_from"]
            if t["kind"] in ("dev", "review"):
                p = c.execute("SELECT * FROM project WHERE name=?", (t["project"],)).fetchone()
                lease["project"] = {
                    "name": p["name"],
                    "gateway_repo": p["gateway_repo"],
                    "default_branch": p["default_branch"],
                    "allowed_paths": json.loads(p["allowed_paths"]),
                    "test_command": p["test_command"],
                }
                lease["branch"] = t["branch"]
                m = _TASK_BRANCH_RE.fullmatch(t["branch"] or "")
                if t["kind"] == "dev" and m and int(m.group(1)) != t["task_id"]:
                    lease["origin_task_id"] = int(m.group(1))  # a follow-up continues that branch
                if t["kind"] == "dev" and t["sync_main"]:
                    lease["sync_main"] = True  # the worker merges main into the branch itself
            # 0143c: the previous run was cut off by a restart and resumed automatically
            from agent_harbor.resume import lease_note

            lease_note(c, t, fence, lease)
            if t["kind"] == "review":
                tr = c.execute("SELECT * FROM change_track WHERE track_id=?", (t["track_id"],)).fetchone()
                lease["review"] = {
                    "sha": t["review_sha"],
                    "branch": t["branch"],
                    "review_branch": "review/" + t["branch"][len("task/") :],
                    "author_agent": t["exclude_agent"],
                    "change_id": tr["change_id"] if tr is not None else None,
                    "round": tr["round"] if tr is not None else 1,
                }
            return lease

    def _check_lease(
        self, c: sqlite3.Connection, agent_id: str, execution_id: int, fencing_token: int
    ) -> sqlite3.Row:
        self._reconcile_overdue(c)
        e = c.execute("SELECT * FROM execution WHERE execution_id=?", (execution_id,)).fetchone()
        if e is None:
            raise LeaseRejected("unknown execution")
        if e["agent_id"] != agent_id:
            raise LeaseRejected("execution belongs to another worker")
        t = c.execute("SELECT * FROM task WHERE task_id=?", (e["task_id"],)).fetchone()
        if e["fencing_token"] != fencing_token or t["fence"] != fencing_token:
            raise LeaseRejected("stale fencing token")
        if t["status"] == "cancelled":
            raise LeaseRejected("task cancelled")
        if e["status"] not in ("leased", "running", "reconciling"):
            raise LeaseRejected(f"lease is {e['status']}")
        return e

    def check_lease(self, agent_id: str, execution_id: int, fencing_token: int) -> sqlite3.Row:
        """The caller holds the current lease of that execution (else LeaseRejected)."""
        with self.tx() as c:
            return self._check_lease(c, agent_id, execution_id, fencing_token)

    def extend_lease(
        self, agent_id: str, execution_id: int, fencing_token: int, lease_seconds: int, pid: int | None = None
    ) -> tuple[str, bool]:
        """Progress from the lease holder. A reconciling execution resumes (the worker was only out
        of contact). Returns (new expiry, resumed)."""
        with self.tx() as c:
            e = self._check_lease(c, agent_id, execution_id, fencing_token)
            resumed = e["status"] == "reconciling"
            now_dt = self.clock()
            expires = iso(now_dt + timedelta(seconds=lease_seconds))
            c.execute(
                "UPDATE execution SET status='running', lease_expires_at=?, pid=COALESCE(?, pid)"
                " WHERE execution_id=?",
                (expires, pid, execution_id),
            )
            c.execute(
                "UPDATE task SET status='running', reconciling_since=NULL, needs_attention=0,"
                " attention_reason=NULL, updated_at=? WHERE task_id=?",
                (iso(now_dt), e["task_id"]),
            )
            c.execute(
                "UPDATE agent SET last_heartbeat=?, status='online', unreachable_since=NULL WHERE agent_id=?",
                (iso(now_dt), agent_id),
            )
            if resumed:
                self.audit(
                    "coordinator",
                    "task.resumed",
                    "ok",
                    entity=f"task:{e['task_id']}",
                    metadata={"execution_id": execution_id},
                )
            return expires, resumed

    def complete_execution(
        self,
        agent_id: str,
        execution_id: int,
        fencing_token: int,
        *,
        ok: bool,
        result: str | None,
        error: str | None,
        session_id: str | None = None,
        cost_usd: float | None = None,
        num_turns: int | None = None,
        duration_ms: int | None = None,
        claude_version: str | None = None,
        model: str | None = None,
        via: str = "complete",
        branch: str | None = None,
        base_sha: str | None = None,
        commit_sha: str | None = None,
        context_tokens: int | None = None,
        summary: dict | None = None,
        rollover_turns: int | None = None,
        rollover_tokens: int | None = None,
        local: dict | None = None,
    ) -> dict:
        """Record the outcome if (and only if) the caller holds the current lease, exactly once:
        the idempotency key is "<execution_id>:<fencing_token>". A repeat of an accepted report
        returns {"duplicate": True} and changes nothing; a stale one raises LeaseRejected."""
        key = f"{execution_id}:{fencing_token}"
        rejected: LeaseRejected | None = None
        with self.tx() as c:
            seen = c.execute("SELECT * FROM completion_receipt WHERE idempotency_key=?", (key,)).fetchone()
            if seen is not None:
                if seen["agent_id"] != agent_id:
                    raise LeaseRejected("execution belongs to another worker")
                return {"task_id": seen["task_id"], "status": seen["status"], "duplicate": True}
            try:
                e = self._check_lease(c, agent_id, execution_id, fencing_token)
            except LeaseRejected as exc:
                # committed (not rolled back): the stale report is recorded as superseded
                c.execute(
                    "UPDATE execution SET status='superseded' WHERE execution_id=? AND agent_id=?"
                    " AND status='expired'",
                    (execution_id, agent_id),
                )
                rejected = exc
            if rejected is None:
                now = self.now()
                status = "completed" if ok else "failed"
                c.execute(
                    "UPDATE execution SET status=?, ended_at=?, session_id=?, cost_usd=?, num_turns=?, duration_ms=?,"
                    " claude_version=?, result=?, error=?, accepted_via=?, base_sha=?, commit_sha=?,"
                    " branch=COALESCE(?, branch), model=?, route=(SELECT route FROM task WHERE task_id=?),"
                    " reported_route=?, validation=?, local_detail=? WHERE execution_id=?",
                    (
                        status,
                        now,
                        session_id,
                        cost_usd,
                        num_turns,
                        duration_ms,
                        claude_version,
                        result,
                        error,
                        via,
                        base_sha,
                        commit_sha,
                        branch,
                        model,
                        e["task_id"],  # route: the coordinator's decision on the task row
                        str((local or {}).get("route"))[:20] if (local or {}).get("route") else None,
                        json.dumps(local["validation"], sort_keys=True)
                        if local and isinstance(local.get("validation"), dict)
                        else None,
                        json.dumps({k: v for k, v in local.items() if k != "validation"}, sort_keys=True)[
                            :4000
                        ]
                        if local
                        else None,
                        execution_id,
                    ),
                )
                c.execute(
                    "UPDATE task SET status=?, result=?, error=?, base_sha=COALESCE(?, base_sha),"
                    " commit_sha=COALESCE(?, commit_sha), reconciling_since=NULL, needs_attention=0,"
                    " attention_reason=NULL, updated_at=? WHERE task_id=?",
                    (status, result, error, base_sha, commit_sha, now, e["task_id"]),
                )
                c.execute(
                    "INSERT INTO completion_receipt (idempotency_key, execution_id, task_id, agent_id, via, status,"
                    " accepted_at) VALUES (?,?,?,?,?,?,?)",
                    (key, execution_id, e["task_id"], agent_id, via, status, now),
                )
                t = c.execute("SELECT * FROM task WHERE task_id=?", (e["task_id"],)).fetchone()
                summary_id = None
                conv = c.execute(
                    "SELECT context_floor_task_id FROM conversation WHERE conversation_id=?",
                    (t["conversation_id"],),
                ).fetchone()
                # a task from before /new must not make its old Claude session the topic's active one
                before_new = conv is not None and t["task_id"] <= (conv["context_floor_task_id"] or 0)
                if session_id and t["kind"] == "chat" and not before_new:
                    from agent_harbor.lanes import host_of

                    owner = host_of(agent_id)  # task 0130: the chat lane records Shelly's session
                    summary_id = self._store_summary(c, t, owner, execution_id, session_id, summary)
                    self._store_session(
                        c,
                        t["conversation_id"],
                        owner,
                        session_id,
                        model,
                        num_turns=num_turns,
                        context_tokens=context_tokens,
                        summary_id=summary_id,
                        rollover_turns=rollover_turns,
                        rollover_tokens=rollover_tokens,
                    )
                c.execute(
                    "UPDATE agent SET last_heartbeat=?, status='online', unreachable_since=NULL WHERE agent_id=?",
                    (now, agent_id),
                )
                return {
                    "task_id": t["task_id"],
                    "execution_id": execution_id,
                    "conversation_id": t["conversation_id"],
                    "status": status,
                    "duplicate": False,
                    "kind": t["kind"],
                    "branch": t["branch"],
                    "commit_sha": commit_sha,
                    "project": t["project"],
                    "track_id": t["track_id"],
                    "review_sha": t["review_sha"],
                    "exclude_agent": t["exclude_agent"],
                    "spawned_by": t["spawned_by"],
                    "summary_id": summary_id,
                    "route": t["route"],
                    "capability_class": t["capability_class"],
                    "escalated_from": t["escalated_from"],
                    "model": model,
                }
        assert rejected is not None
        raise rejected

    def _store_summary(
        self,
        c: sqlite3.Connection,
        t: sqlite3.Row,
        agent_id: str,
        execution_id: int,
        session_id: str,
        summary: dict | None,
    ) -> int | None:
        """A rollover summary is accepted only for the session that was active for THIS
        conversation and worker, and only if the run then moved to a new session."""
        if not summary or not isinstance(summary.get("text"), str) or not summary["text"].strip():
            return None
        cur = c.execute(
            "SELECT session_id FROM session WHERE conversation_id=? AND agent_id=? AND status='active'",
            (t["conversation_id"], agent_id),
        ).fetchone()
        old = summary.get("from_session_id")
        if cur is None or cur["session_id"] != old or old == session_id:
            self.audit(
                agent_id,
                "session.summary",
                "refused",
                entity=f"task:{t['task_id']}",
                metadata={"reason": "not the active session of this conversation"},
            )
            return None
        ins = c.execute(
            "INSERT INTO conversation_summary (conversation_id, agent_id, from_session_id, execution_id, summary,"
            " created_at) VALUES (?,?,?,?,?,?)",
            (t["conversation_id"], agent_id, old, execution_id, summary["text"][:20_000], self.now()),
        )
        self.audit(
            agent_id,
            "session.rollover",
            "ok",
            entity=f"conversation:{t['conversation_id']}",
            metadata={"from": old, "to": session_id, "summary_id": ins.lastrowid},
        )
        return int(ins.lastrowid)

    # ---- journal replay ---------------------------------------------------------------------------

    def classify_replay(self, agent_id: str, execution_id: int, fencing_token: int) -> str:
        """What a replayed journal entry can still mean: 'rejected' (not this worker's),
        'duplicate' (already accepted), 'superseded' (stale fence), 'cancelled', or 'current'."""
        with self.tx() as c:
            e = c.execute("SELECT * FROM execution WHERE execution_id=?", (execution_id,)).fetchone()
            if e is None or e["agent_id"] != agent_id:
                return "rejected"
            c.execute("UPDATE execution SET replayed_at=? WHERE execution_id=?", (self.now(), execution_id))
            key = f"{execution_id}:{fencing_token}"
            if c.execute("SELECT 1 FROM completion_receipt WHERE idempotency_key=?", (key,)).fetchone():
                return "duplicate"
            t = c.execute("SELECT * FROM task WHERE task_id=?", (e["task_id"],)).fetchone()
            if (
                e["fencing_token"] != fencing_token
                or t["fence"] != fencing_token
                or e["status"]
                in (
                    "expired",
                    "superseded",
                )
            ):
                c.execute(
                    "UPDATE execution SET status='superseded' WHERE execution_id=? AND status='expired'",
                    (execution_id,),
                )
                return "superseded"
            if t["status"] == "cancelled" or e["status"] == "cancelled":
                return "cancelled"
            if e["status"] in ("completed", "failed"):
                return "duplicate"
            return "current"

    def requeue_unstarted(self, agent_id: str, execution_id: int) -> bool:
        """The journal proves the execution never started anything: give the task back to the queue
        (this is not a rerun; nothing ran)."""
        with self.tx() as c:
            e = c.execute("SELECT * FROM execution WHERE execution_id=?", (execution_id,)).fetchone()
            if (
                e is None
                or e["agent_id"] != agent_id
                or e["status"] not in ("leased", "running", "reconciling")
            ):
                return False
            now = self.now()
            c.execute(
                "UPDATE execution SET status='expired', ended_at=? WHERE execution_id=?", (now, execution_id)
            )
            c.execute(
                "UPDATE task SET status='queued', reconciling_since=NULL, needs_attention=0, attention_reason=NULL,"
                " attention_notified_at=NULL, updated_at=? WHERE task_id=? AND fence=?",
                (now, e["task_id"], e["fencing_token"]),
            )
            self.audit(
                "coordinator",
                "task.requeued",
                "ok",
                entity=f"task:{e['task_id']}",
                metadata={"execution_id": execution_id, "reason": "journal: never started"},
            )
            return True

    def unreplayed_reconciling(self, agent_id: str) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM execution WHERE agent_id=? AND status='reconciling' AND replayed_at IS NULL",
            (agent_id,),
        )

    def mark_replayed(self, execution_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE execution SET replayed_at=? WHERE execution_id=?", (self.now(), execution_id))

    # ---- attention, cancel, retry -------------------------------------------------------------------

    def flag_attention(self, task_id: int, reason: str) -> bool:
        """Mark a task as needing the owner. True if this is news (not flagged with this reason yet)."""
        with self.tx() as c:
            t = c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
            if t is None or (t["needs_attention"] and t["attention_reason"] == reason):
                return False
            now = self.now()
            c.execute(
                "UPDATE task SET status=CASE WHEN status IN ('assigned','running') THEN 'reconciling'"
                " ELSE status END, reconciling_since=COALESCE(reconciling_since, ?), needs_attention=1,"
                " attention_reason=?, updated_at=? WHERE task_id=?",
                (now, reason, now, task_id),
            )
            self.audit(
                "coordinator", "task.attention", "ok", entity=f"task:{task_id}", metadata={"reason": reason}
            )
            return True

    def attention_due(self, threshold_s: int) -> list[sqlite3.Row]:
        """Reconciling tasks the owner has not been told about: flagged ambiguous, or reconciling
        for longer than the threshold."""
        cutoff = iso(self.clock() - timedelta(seconds=threshold_s))
        return self.query(
            "SELECT * FROM task WHERE status='reconciling' AND attention_notified_at IS NULL AND"
            " (needs_attention=1 OR reconciling_since < ?) ORDER BY task_id",
            (cutoff,),
        )

    def mark_attention_notified(self, task_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE task SET attention_notified_at=? WHERE task_id=?", (self.now(), task_id))

    def cancel_task(self, task_id: int, *, actor: str) -> tuple[bool, str]:
        """`actor` is the authenticated sender (``telegram:<user id>`` from the update)."""
        _check_actor(actor)
        with self.tx() as c:
            t = c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
            if t is None:
                return False, "no such task"
            if t["status"] in FINAL_TASK_STATES:
                return False, f"already {t['status']}"
            now = self.now()
            c.execute(
                "UPDATE execution SET status='cancelled', ended_at=? WHERE task_id=? AND fencing_token=?"
                " AND status IN ('leased','running','reconciling')",
                (now, task_id, t["fence"]),
            )
            c.execute(
                "UPDATE task SET status='cancelled', needs_attention=0, updated_at=? WHERE task_id=?",
                (now, task_id),
            )
            self.audit(
                actor,
                "task.cancel",
                "ok",
                entity=f"task:{task_id}",
                metadata={"from": t["status"]},
            )
            return True, f"was {t['status']}"

    def mark_stop_requested(self, task_id: int) -> None:
        """Task 0134 (WP5): record when Stop was asked on the task's current execution (migration
        0052 `execution.stop_requested`). The cancel itself is cancel_task; this is the record."""
        with self.tx() as c:
            c.execute(
                "UPDATE execution SET stop_requested=COALESCE(stop_requested, ?) WHERE task_id=?"
                " AND fencing_token=(SELECT fence FROM task WHERE task_id=?)",
                (self.now(), task_id, task_id),
            )

    def retry_task(self, task_id: int, *, actor: str) -> tuple[bool, str]:
        """The owner's explicit decision to run a reconciling or failed task again. The old
        execution's fence is void from now on: a late report from it is `superseded`. `actor` is
        the authenticated sender (``telegram:<user id>`` from the update)."""
        _check_actor(actor)
        with self.tx() as c:
            t = c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
            if t is None:
                return False, "no such task"
            if t["status"] not in ("reconciling", "failed", "blocked"):
                return (
                    False,
                    f"only reconciling, failed or blocked tasks can be retried (it is {t['status']})",
                )
            now = self.now()
            c.execute(
                "UPDATE execution SET status='expired', ended_at=? WHERE task_id=? AND fencing_token=?"
                " AND status IN ('leased','running','reconciling')",
                (now, task_id, t["fence"]),
            )
            c.execute(
                "UPDATE task SET status='queued', error=NULL, reconciling_since=NULL, needs_attention=0,"
                " attention_reason=NULL, attention_notified_at=NULL, updated_at=? WHERE task_id=?",
                (now, task_id),
            )
            self.audit(
                actor,
                "task.retry",
                "ok",
                entity=f"task:{task_id}",
                metadata={"from": t["status"]},
            )
            return True, f"was {t['status']}"

    def task_evidence(self, task_id: int) -> dict:
        """Coordinator-side facts about one task (for drills): status, executions, replies, history."""
        t = self.task(task_id)
        if t is None:
            return {}
        execs = self.executions_for_task(task_id)
        replies = self.one(
            "SELECT COUNT(*) AS n FROM outbound_message WHERE task_id=? AND kind LIKE 'agent:%'", (task_id,)
        )["n"]
        events = [
            r["operation"]
            for r in self.query(
                "SELECT operation FROM audit_event WHERE entity=? ORDER BY id", (f"task:{task_id}",)
            )
        ]
        receipts = self.query("SELECT via, status FROM completion_receipt WHERE task_id=?", (task_id,))
        tr = self.track(t["track_id"]) or self.one(
            "SELECT * FROM change_track WHERE origin_task_id=? ORDER BY track_id DESC LIMIT 1", (task_id,)
        )
        participants = {e["agent_id"] for e in execs}
        change = None
        if tr is not None:
            related = self.query(
                "SELECT task_id, kind FROM task WHERE track_id=? ORDER BY task_id", (tr["track_id"],)
            )
            for r in related:
                participants |= {e["agent_id"] for e in self.executions_for_task(r["task_id"])}
            participants |= {e["agent_id"] for e in self.executions_for_task(tr["origin_task_id"])}
            gate: dict[str, Any] = {}
            if tr["change_id"] is not None:
                cid = tr["change_id"]
                gate = {
                    "change_request": [
                        dict(r)
                        for r in self.query(
                            "SELECT author_agent, task_id, state FROM change_request WHERE change_id=?",
                            (cid,),
                        )
                    ],
                    "review": [
                        dict(r)
                        for r in self.query(
                            "SELECT sha, reviewer_agent, verdict FROM review WHERE change_id=? ORDER BY review_id",
                            (cid,),
                        )
                    ],
                    "test_run": [
                        dict(r)
                        for r in self.query(
                            "SELECT sha, agent, command, passed, output_hash FROM test_run WHERE change_id=?"
                            " ORDER BY run_id",
                            (cid,),
                        )
                    ],
                    "approval": [
                        dict(r)
                        for r in self.query(
                            "SELECT sha, decided_by, decision, consumed_at IS NOT NULL AS consumed FROM approval"
                            " WHERE change_id=? ORDER BY approval_id",
                            (cid,),
                        )
                    ],
                    "merge_record": [
                        dict(r)
                        for r in self.query(
                            "SELECT sha, previous_main, reviewer_agent, author_agent FROM merge_record WHERE change_id=?",
                            (cid,),
                        )
                    ],
                }
            change = {
                "track_id": tr["track_id"],
                "change_id": tr["change_id"],
                "state": tr["state"],
                "branch": tr["branch"],
                "author_agent": tr["author_agent"],
                "head_sha": tr["head_sha"],
                "merged_sha": tr["merged_sha"],
                "risk": tr["risk"],
                "round": tr["round"],
                "tasks": [dict(r) for r in related],
                "reviews": [
                    {
                        k: r[k]
                        for k in (
                            "task_id",
                            "agent_id",
                            "sha",
                            "verdict",
                            "tests_passed",
                            "review_branch_pushed",
                            "test_output_hash",
                            "outcome",
                        )
                    }
                    for r in self.review_reports(tr["track_id"])
                ],
                "approvals": [
                    {"approval_id": a["approval_id"], "status": a["status"]}
                    for a in self.approval_requests(tr["track_id"])
                ],
                "merge_messages": self.one(
                    "SELECT COUNT(*) AS n FROM outbound_message WHERE task_id=? AND text LIKE ?",
                    (tr["origin_task_id"], "%: Merged %"),
                )["n"],
                "gate": gate,
                "events": [
                    r["operation"]
                    for r in self.query(
                        "SELECT operation FROM audit_event WHERE entity=? ORDER BY id",
                        (f"track:{tr['track_id']}",),
                    )
                ],
            }
        return {
            "task_id": task_id,
            "status": t["status"],
            "kind": t["kind"],
            "branch": t["branch"],
            "commit_sha": t["commit_sha"],
            "executions": [
                {
                    "execution_id": e["execution_id"],
                    "agent_id": e["agent_id"],
                    "status": e["status"],
                    "fencing_token": e["fencing_token"],
                    "accepted_via": e["accepted_via"],
                }
                for e in execs
            ],
            "agent_replies": int(replies),
            "receipts": [dict(r) for r in receipts],
            "events": events,
            "participants": sorted(participants),
            "change": change,
        }

    # ---- Phase 3: change tracks, review reports, approval requests ---------------------------------

    def track(self, track_id: int | None) -> sqlite3.Row | None:
        if track_id is None:
            return None
        return self.one("SELECT * FROM change_track WHERE track_id=?", (track_id,))

    def active_track(self, repo: str, branch: str) -> sqlite3.Row | None:
        q = ",".join("?" * len(TRACK_ACTIVE_STATES))
        return self.one(
            f"SELECT * FROM change_track WHERE repo=? AND branch=? AND state IN ({q})",
            (repo, branch, *TRACK_ACTIVE_STATES),
        )

    def tracks(self, states: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
        if not states:
            return self.query("SELECT * FROM change_track ORDER BY track_id")
        q = ",".join("?" * len(states))
        return self.query(f"SELECT * FROM change_track WHERE state IN ({q}) ORDER BY track_id", tuple(states))

    def create_track(
        self,
        project: str,
        repo: str,
        branch: str,
        author_agent: str,
        origin_task_id: int,
        conversation_id: int,
        head_sha: str,
    ) -> int:
        with self.tx() as c:
            now = self.now()
            cur = c.execute(
                "INSERT INTO change_track (project, repo, branch, author_agent, origin_task_id, conversation_id,"
                " head_sha, head_task_id, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'opening', ?, ?)",
                (
                    project,
                    repo,
                    branch,
                    author_agent,
                    origin_task_id,
                    conversation_id,
                    head_sha,
                    origin_task_id,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def update_track(
        self,
        track_id: int,
        expect_state: str | tuple[str, ...] | None = None,
        expect_head: str | None = None,
        **fields: Any,
    ) -> bool:
        """Compare-and-set: update only while the track is still in the expected state (and on the
        expected head sha). False means something moved meanwhile (e.g. a new push)."""
        allowed = {
            "change_id",
            "head_sha",
            "head_task_id",
            "state",
            "review_task_id",
            "round",
            "risk",
            "merged_sha",
            "last_error",
            "waiting_notice_sha",
            "override_sha",
            "override_by",
        }
        if not fields or set(fields) - allowed:
            raise ValueError(f"bad track fields {sorted(fields)}")
        sets = ", ".join(f"{k}=?" for k in fields) + ", updated_at=?"
        params: list[Any] = [*fields.values(), self.now(), track_id]
        where = "track_id=?"
        if expect_state is not None:
            states = (expect_state,) if isinstance(expect_state, str) else tuple(expect_state)
            where += " AND state IN (%s)" % ",".join("?" * len(states))
            params += list(states)
        if expect_head is not None:
            where += " AND head_sha=?"
            params.append(expect_head)
        with self.tx() as c:
            return c.execute(f"UPDATE change_track SET {sets} WHERE {where}", tuple(params)).rowcount == 1

    def cancel_superseded(self, task_id: int, reason: str) -> bool:
        """The coordinator voids a task nobody needs any more (a review of an older sha). A worker
        still running it is stopped at its next progress report; its late result is ignored."""
        with self.tx() as c:
            t = c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
            if t is None or t["status"] in FINAL_TASK_STATES:
                return False
            now = self.now()
            c.execute(
                "UPDATE execution SET status='cancelled', ended_at=? WHERE task_id=? AND fencing_token=?"
                " AND status IN ('leased','running','reconciling')",
                (now, task_id, t["fence"]),
            )
            c.execute(
                "UPDATE task SET status='cancelled', needs_attention=0, error=?, updated_at=? WHERE task_id=?",
                (reason[:500], now, task_id),
            )
            self.audit(
                "coordinator", "task.cancel", "ok", entity=f"task:{task_id}", metadata={"reason": reason}
            )
            return True

    def add_review_report(
        self,
        track_id: int,
        task_id: int,
        execution_id: int,
        agent_id: str,
        r: dict,
        outcome: str | None = None,
    ) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO review_report (track_id, task_id, execution_id, agent_id, sha, verdict, tests_passed,"
                " findings, summary, test_command, test_output_hash, test_exit_code, test_passed_count,"
                " test_failed_count, test_skipped_count, review_branch, review_branch_pushed, outcome,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    track_id,
                    task_id,
                    execution_id,
                    agent_id,
                    r["sha"],
                    r["verdict"],
                    1 if r.get("tests_passed") else 0,
                    json.dumps(r.get("findings") or [], sort_keys=True),
                    (r.get("summary") or "")[:20000],
                    r.get("test_command"),
                    r.get("test_output_hash"),
                    r.get("test_exit_code"),
                    r.get("test_passed_count"),
                    r.get("test_failed_count"),
                    r.get("test_skipped_count"),
                    r.get("review_branch"),
                    1 if r.get("review_branch_pushed") else 0,
                    outcome,
                    self.now(),
                ),
            )
            return int(cur.lastrowid)

    def review_report_for_task(self, task_id: int | None) -> sqlite3.Row | None:
        if task_id is None:
            return None
        return self.one(
            "SELECT * FROM review_report WHERE task_id=? ORDER BY report_id DESC LIMIT 1", (task_id,)
        )

    def review_reports(self, track_id: int) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM review_report WHERE track_id=? ORDER BY report_id", (track_id,))

    def set_report_outcome(self, report_id: int, outcome: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE review_report SET outcome=? WHERE report_id=?", (outcome[:500], report_id))

    def create_approval_request(
        self,
        track: sqlite3.Row,
        sha: str,
        action_hash: str,
        risk_reasons: list[str],
        files: list[str],
        ttl_s: int,
        kind: str = "merge",
    ) -> int:
        """kind 'merge': a high-risk merge approval; 'owner_override': the confirm step of
        "Approve without review" (the owner merges a waiting change without an agent review)."""
        if kind not in ("merge", "owner_override"):
            raise ValueError("bad approval kind")
        with self.tx() as c:
            now_dt = self.clock()
            cur = c.execute(
                "INSERT INTO approval_request (track_id, change_id, repo, branch, sha, action_hash, risk_reasons,"
                " files, status, created_at, expires_at, kind) VALUES (?,?,?,?,?,?,?,?, 'pending', ?, ?, ?)",
                (
                    track["track_id"],
                    track["change_id"],
                    track["repo"],
                    track["branch"],
                    sha,
                    action_hash,
                    json.dumps(risk_reasons),
                    json.dumps(files),
                    iso(now_dt),
                    iso(now_dt + timedelta(seconds=ttl_s)),
                    kind,
                ),
            )
            return int(cur.lastrowid)

    def approval_request(self, approval_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM approval_request WHERE approval_id=?", (approval_id,))

    def approval_requests(self, track_id: int | None = None, status: str | None = None) -> list[sqlite3.Row]:
        sql, params = "SELECT * FROM approval_request WHERE 1=1", []
        if track_id is not None:
            sql += " AND track_id=?"
            params.append(track_id)
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        return self.query(sql + " ORDER BY approval_id", tuple(params))

    def set_approval_status(
        self, approval_id: int, status: str, expect: str | tuple[str, ...] = "pending", **fields: Any
    ) -> bool:
        """Compare-and-set on the approval status: an approval is decided exactly once."""
        allowed = {"decided_at", "decided_by", "harbor_approval_id", "detail"}
        if set(fields) - allowed:
            raise ValueError("bad approval fields")
        expect_t = (expect,) if isinstance(expect, str) else tuple(expect)
        sets = ", ".join(["status=?", *(f"{k}=?" for k in fields)])
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE approval_request SET {sets} WHERE approval_id=? AND status IN"
                f" ({','.join('?' * len(expect_t))})",
                (status, *fields.values(), approval_id, *expect_t),
            )
            return cur.rowcount == 1

    def expired_approvals(self) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM approval_request WHERE status='pending' AND expires_at <= ? ORDER BY approval_id",
            (self.now(),),
        )

    # ---- outbound -----------------------------------------------------------------------------

    def enqueue_outbound(
        self,
        chat_id: int,
        thread_id: int | None,
        text: str,
        conversation_id: int | None = None,
        task_id: int | None = None,
        kind: str = "reply",
        reply_markup: dict | None = None,
        subject: tuple[str, str | int] | None = None,
    ) -> int:
        """`subject` (task 0132): (kind, id) of what the card is about; default: derived from `kind`
        ('matter:12' -> ('matter', '12')). A reply to the card binds to it (gateway/card_binding)."""
        sk, sid = (subject[0], str(subject[1])) if subject else subject_of_kind(kind)
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO outbound_message (chat_id, message_thread_id, text, conversation_id, task_id, kind,"
                " created_at, reply_markup) VALUES (?,?,?,?,?,?,?,?)",
                (
                    chat_id,
                    thread_id,
                    text,
                    conversation_id,
                    task_id,
                    kind,
                    self.now(),
                    json.dumps(reply_markup, sort_keys=True) if reply_markup else None,
                ),
            )
            oid = int(cur.lastrowid)
            if sk and _has_subjects(c):
                c.execute(
                    "UPDATE outbound_message SET subject_kind=?, subject_id=? WHERE id=?", (sk, sid, oid)
                )
            return oid

    def pending_outbound(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM outbound_message WHERE status='pending' ORDER BY id LIMIT ?", (limit,)
        )

    def release_outbound_claims(self, older_than_s: float | None = None) -> int:
        """Return 'sending' rows to 'pending' (all of them at startup, or claims older than N s).
        Chunks already delivered stay recorded in chunks_sent and are not resent."""
        with self.tx() as c:
            if older_than_s is None:
                cur = c.execute(
                    "UPDATE outbound_message SET status='pending', claim_token=NULL, claimed_at=NULL"
                    " WHERE status='sending'"
                )
            else:
                cutoff = iso(self.clock() - timedelta(seconds=older_than_s))
                cur = c.execute(
                    "UPDATE outbound_message SET status='pending', claim_token=NULL, claimed_at=NULL"
                    " WHERE status='sending' AND claimed_at < ?",
                    (cutoff,),
                )
            return cur.rowcount

    def release_outbound(self, ids: list[int], claim: str) -> None:
        with self.tx() as c:
            for out_id in ids:
                c.execute(
                    "UPDATE outbound_message SET status='pending', claim_token=NULL, claimed_at=NULL"
                    " WHERE id=? AND claim_token=? AND status='sending'",
                    (out_id, claim),
                )

    def claim_outbound(self, limit: int = 20) -> tuple[str, list[sqlite3.Row]]:
        """Atomically claim up to `limit` pending rows for delivery: (claim_token, rows).
        A row claimed here is invisible to every other flush until released or finished."""
        token = secrets.token_hex(16)
        with self.tx() as c:
            c.execute(
                "UPDATE outbound_message SET status='sending', claim_token=?, claimed_at=? WHERE id IN"
                " (SELECT id FROM outbound_message WHERE status='pending' ORDER BY id LIMIT ?)",
                (token, self.now(), limit),
            )
            rows = list(c.execute("SELECT * FROM outbound_message WHERE claim_token=? ORDER BY id", (token,)))
        return token, rows

    def set_outbound_edit_id(self, out_id: int, message_id: int | None) -> None:
        """Task 0134 (WP5 edit fallback): the placeholder message this reply's first chunk replaces."""
        with self.tx() as c:
            c.execute("UPDATE outbound_message SET edit_message_id=? WHERE id=?", (message_id, out_id))

    def outbound_chunk_sent(
        self, out_id: int, claim: str, chunks_sent: int, telegram_message_id: int
    ) -> bool:
        """Record that chunks [0, chunks_sent) are delivered. False if the claim was lost."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE outbound_message SET chunks_sent=?, telegram_message_id=?"
                " WHERE id=? AND claim_token=? AND status='sending'",
                (chunks_sent, telegram_message_id, out_id, claim),
            )
            return cur.rowcount == 1

    def outbound_sent(self, out_id: int, telegram_message_id: int | None, claim: str | None = None) -> bool:
        with self.tx() as c:
            cur = c.execute(
                "UPDATE outbound_message SET status='sent', sent_at=?,"
                " telegram_message_id=COALESCE(?, telegram_message_id), attempts=attempts+1,"
                " claim_token=NULL WHERE id=? AND status IN ('pending', 'sending')"
                " AND (? IS NULL OR claim_token=?)",
                (self.now(), telegram_message_id, out_id, claim, claim),
            )
            if cur.rowcount != 1:
                return False
            row = c.execute("SELECT * FROM outbound_message WHERE id=?", (out_id,)).fetchone()
            if row["conversation_id"] is not None:
                c.execute(
                    "INSERT INTO message (conversation_id, direction, author, task_id, text, telegram_message_id,"
                    " created_at) VALUES (?, 'out', ?, ?, ?, ?, ?)",
                    (
                        row["conversation_id"],
                        _author(row),
                        row["task_id"],
                        row["text"],
                        row["telegram_message_id"],
                        self.now(),
                    ),
                )
            return True

    def outbound_failed(self, out_id: int, error: str, final: bool, claim: str | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE outbound_message SET attempts=attempts+1, last_error=?, status=?, claim_token=NULL,"
                " claimed_at=NULL WHERE id=? AND status IN ('pending', 'sending')"
                " AND (? IS NULL OR claim_token=?)",
                (error[:500], "failed" if final else "pending", out_id, claim, claim),
            )

    def outbound(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM outbound_message ORDER BY id")


def _author(row: sqlite3.Row) -> str:
    kind = row["kind"] or "reply"
    if kind.startswith("channel:"):  # task 0064: a project program's post (harbor-say)
        return "program:" + kind.split(":", 1)[1]
    return kind.split(":", 1)[1] if kind.startswith("agent:") else "coordinator"
