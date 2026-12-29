"""Phase 4 repository methods: child tasks and dependencies, agent messages, lease context
materials, context provenance, conversation summaries and search.

Mixed into `Database` (agent_harbor.db.repository). The coordinator only records and selects
here: it never reads project files or assembles a prompt. The worker builds the context
(agent_harbor.worker.context) from what the lease carries plus the project's own repository at
the current main revision, and reports back what it used (provenance).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

FINAL = ("completed", "failed", "cancelled")
SUMMARY_MAX = 20_000
RECENT_MESSAGES = 8
RECENT_MESSAGE_CHARS = 1_000
# task 0131 (design 3.4): fresh chat sessions get 16 x 1,200 while `topic_timeline` is on
RECENT_MESSAGES_V2 = 16
RECENT_MESSAGE_CHARS_V2 = 1_200
DEPENDENCY_RESULT_CHARS = 4_000
HANDOFF_CHARS = 4_000
DOCUMENT_MAX = 64_000
PROVENANCE_KINDS = (
    "task_brief",
    "summary",
    "recent_messages",
    "session",
    "context_file",
    "decisions_file",
    "referenced_file",
    "dependency_result",
    "handoff",
)
AGENT_MESSAGE_TYPES = ("handoff", "finding", "question", "answer", "plan", "result", "note")
SEARCH_KINDS = ("task", "message", "decision", "context", "commit", "artifact", "summary", "agent_message")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_DOC_PATHS = {"DECISIONS.md": "decision", "CONTEXT.md": "context"}
_FILTER_RE = re.compile(r"^(project|kind|since):(\S+)$")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


class MemoryMixin:
    # Provided by Database: tx(), query(), one(), now(), audit(), conn, _lock
    conn: sqlite3.Connection

    # ---- child tasks and the dependency graph ----------------------------------------------------

    def create_child_tasks(
        self, parent_task_id: int, children: list[dict], *, aggregate: bool = True
    ) -> list[int]:
        """Insert validated children of `parent_task_id` (each: key, prompt, target_agent or None,
        depends_on = list of sibling keys). Idempotent per (parent, key): a repeat returns the
        existing ids. A child with dependencies starts in `waiting_for_dependency`."""
        with self.tx() as c:
            parent = c.execute("SELECT * FROM task WHERE task_id=?", (parent_task_id,)).fetchone()
            if parent is None:
                raise ValueError("no such parent task")
            now = self.now()
            ids: dict[str, int] = {}
            for ch in children:
                row = c.execute(
                    "SELECT task_id FROM task WHERE spawned_by=? AND child_key=?", (parent_task_id, ch["key"])
                ).fetchone()
                if row is not None:
                    ids[ch["key"]] = int(row["task_id"])
                    continue
                status = "waiting_for_dependency" if ch.get("depends_on") else "queued"
                cur = c.execute(
                    "INSERT INTO task (conversation_id, kind, prompt, target_agent, required_capability, status,"
                    " project, spawned_by, child_key, created_at, updated_at)"
                    " VALUES (?, 'chat', ?, ?, 'chat', ?, ?, ?, ?, ?, ?)",
                    (
                        parent["conversation_id"],
                        ch["prompt"],
                        ch.get("target_agent"),
                        status,
                        parent["project"],
                        parent_task_id,
                        ch["key"],
                        now,
                        now,
                    ),
                )
                ids[ch["key"]] = int(cur.lastrowid)
            for ch in children:
                for dep in ch.get("depends_on") or ():
                    c.execute(
                        "INSERT OR IGNORE INTO task_dependency (task_id, depends_on) VALUES (?, ?)",
                        (ids[ch["key"]], ids[dep]),
                    )
            if aggregate:
                c.execute("UPDATE task SET aggregate=1, updated_at=? WHERE task_id=?", (now, parent_task_id))
            return [ids[ch["key"]] for ch in children]

    def children_of(self, task_id: int) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM task WHERE spawned_by=? ORDER BY task_id", (task_id,))

    def dependencies_of(self, task_id: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT t.* FROM task_dependency d JOIN task t ON t.task_id=d.depends_on WHERE d.task_id=?"
            " ORDER BY t.task_id",
            (task_id,),
        )

    def dependents_of(self, task_id: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT t.* FROM task_dependency d JOIN task t ON t.task_id=d.task_id WHERE d.depends_on=?"
            " ORDER BY t.task_id",
            (task_id,),
        )

    def release_dependents(self, task_id: int) -> list[tuple[int, str]]:
        """After `task_id` reached a final state: every dependent whose dependencies are all final
        is queued (all completed) or failed (one failed or was cancelled), transitively."""
        out: list[tuple[int, str]] = []
        with self.tx() as c:
            todo = [task_id]
            while todo:
                tid = todo.pop()
                for dep in self.dependents_of(tid):
                    if dep["status"] != "waiting_for_dependency":
                        continue
                    states = [r["status"] for r in self.dependencies_of(dep["task_id"])]
                    if any(s not in FINAL for s in states):
                        continue
                    now = self.now()
                    if all(s == "completed" for s in states):
                        c.execute(
                            "UPDATE task SET status='queued', updated_at=? WHERE task_id=?",
                            (now, dep["task_id"]),
                        )
                        out.append((dep["task_id"], "queued"))
                    else:
                        bad = [
                            r["task_id"]
                            for r in self.dependencies_of(dep["task_id"])
                            if r["status"] != "completed"
                        ]
                        c.execute(
                            "UPDATE task SET status='failed', error=?, updated_at=? WHERE task_id=?",
                            (
                                f"dependency {', '.join('%04d' % b for b in bad)} did not complete",
                                now,
                                dep["task_id"],
                            ),
                        )
                        out.append((dep["task_id"], "failed"))
                        todo.append(dep["task_id"])
                    self.audit(
                        "coordinator",
                        "task.dependency",
                        out[-1][1],
                        entity=f"task:{dep['task_id']}",
                        metadata={"after": tid},
                    )
        return out

    @staticmethod
    def would_cycle(edges: dict[str, list[str]]) -> bool:
        """True if the key -> depends_on graph has a cycle (or names an unknown key)."""
        state: dict[str, int] = {}

        def visit(k: str) -> bool:
            if k not in edges:
                return True
            if state.get(k) == 1:
                return True
            if state.get(k) == 2:
                return False
            state[k] = 1
            if any(visit(d) for d in edges[k]):
                return True
            state[k] = 2
            return False

        return any(visit(k) for k in edges)

    def root_task_id(self, task_id: int) -> int:
        seen = set()
        tid = task_id
        while tid not in seen:
            seen.add(tid)
            row = self.one("SELECT spawned_by FROM task WHERE task_id=?", (tid,))
            if row is None or row["spawned_by"] is None:
                return tid
            tid = int(row["spawned_by"])
        return tid

    def mark_aggregated(self, task_id: int) -> bool:
        """Compare-and-set: True once, for the caller that queues the aggregated reply."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE task SET aggregated_at=?, status=CASE WHEN status IN ('waiting_for_dependency','completed')"
                " THEN 'completed' ELSE status END, updated_at=? WHERE task_id=? AND aggregated_at IS NULL",
                (self.now(), self.now(), task_id),
            )
            return cur.rowcount == 1

    def set_waiting_for_children(self, task_id: int) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE task SET status='waiting_for_dependency', updated_at=? WHERE task_id=?"
                " AND status IN ('completed','failed') AND aggregated_at IS NULL",
                (self.now(), task_id),
            )

    # ---- structured agent messages -------------------------------------------------------------

    def add_agent_message(
        self,
        sender: str,
        type_: str,
        payload: dict,
        *,
        task_id: int | None = None,
        receiver: str | None = None,
        correlation_id: str | None = None,
    ) -> int:
        if type_ not in AGENT_MESSAGE_TYPES:
            raise ValueError("unknown agent message type")
        body = json.dumps(payload, sort_keys=True)
        if len(body) > 50_000:
            raise ValueError("agent message payload too large")
        with self.tx() as c:
            conv = project = None
            if task_id is not None:
                t = c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
                if t is None:
                    raise ValueError("no such task")
                conv, project = t["conversation_id"], t["project"]
                correlation_id = correlation_id or f"task:{self.root_task_id(task_id)}"
            cur = c.execute(
                "INSERT INTO agent_message (correlation_id, sender, receiver, task_id, conversation_id, project,"
                " type, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (correlation_id or "none", sender, receiver, task_id, conv, project, type_, body, self.now()),
            )
            return int(cur.lastrowid)

    def agent_messages(self, task_ids: list[int], receiver: str | None = None) -> list[sqlite3.Row]:
        if not task_ids:
            return []
        marks = ",".join("?" * len(task_ids))
        sql = f"SELECT * FROM agent_message WHERE task_id IN ({marks})"
        params: list[Any] = list(task_ids)
        if receiver is not None:
            sql += " AND (receiver IS NULL OR receiver=?)"
            params.append(receiver)
        return self.query(sql + " ORDER BY agent_message_id", tuple(params))

    def task_participants(self, task_id: int) -> set[str]:
        return {
            r["agent_id"] for r in self.query("SELECT agent_id FROM execution WHERE task_id=?", (task_id,))
        }

    def task_family(self, task_id: int) -> list[int]:
        """The root of the spawn tree and every task in it (same conversation by construction)."""
        root = self.root_task_id(task_id)
        out, todo = [], [root]
        while todo:
            tid = todo.pop()
            out.append(tid)
            todo += [r["task_id"] for r in self.query("SELECT task_id FROM task WHERE spawned_by=?", (tid,))]
        return sorted(out)

    # ---- lease context materials (raw records; the worker assembles them) ------------------------

    def lease_context(self, c: sqlite3.Connection, t: sqlite3.Row, agent_id: str) -> dict:
        """What the worker's context builder may use for task `t`, all scoped to t's own
        conversation (and project): its latest summary, the recent messages, the results of the
        tasks it depends on and handoff messages addressed to it. Nothing from another topic."""
        cid = t["conversation_id"]
        # /new (task 0021): nothing at or before the conversation's floors reaches the context
        conv = c.execute(
            "SELECT context_floor_message_id, context_floor_summary_id, context_floor_task_id"
            " FROM conversation WHERE conversation_id=?",
            (cid,),
        ).fetchone()
        msg_floor = (conv["context_floor_message_id"] if conv is not None else None) or 0
        summary_floor = (conv["context_floor_summary_id"] if conv is not None else None) or 0
        task_floor = (conv["context_floor_task_id"] if conv is not None else None) or 0
        s = c.execute(
            "SELECT * FROM conversation_summary WHERE conversation_id=? AND summary_id>?"
            " ORDER BY summary_id DESC LIMIT 1",
            (cid, summary_floor),
        ).fetchone()
        summary = None
        if s is not None:
            summary = {
                "summary_id": s["summary_id"],
                "text": s["summary"][:SUMMARY_MAX],
                "from_session_id": s["from_session_id"],
                "agent_id": s["agent_id"],
                "created_at": s["created_at"],
            }
        from agent_harbor import chat_timeline

        clock = getattr(self, "clock", None)
        tl = chat_timeline.lease_fields(c, t, agent_id, now=clock() if callable(clock) else None)  # task 0131: {} unless a plain chat turn
        n_recent, n_chars = (
            (RECENT_MESSAGES_V2, RECENT_MESSAGE_CHARS_V2) if tl else (RECENT_MESSAGES, RECENT_MESSAGE_CHARS)
        )
        recent = [
            {
                "direction": r["direction"],
                "author": r["author"],
                "text": r["text"][:n_chars],
                "created_at": r["created_at"],
            }
            for r in reversed(
                c.execute(
                    # a late answer to a task from before /new is not part of the new conversation
                    "SELECT * FROM message WHERE conversation_id=? AND message_id>?"
                    " AND (task_id IS NULL OR task_id>?) ORDER BY message_id DESC LIMIT ?",
                    (cid, msg_floor, task_floor, n_recent),
                ).fetchall()
            )
        ]
        deps = []
        for d in c.execute(
            "SELECT t.* FROM task_dependency x JOIN task t ON t.task_id=x.depends_on WHERE x.task_id=?"
            " AND t.conversation_id=? ORDER BY t.task_id",
            (t["task_id"], cid),
        ).fetchall():
            ex = c.execute(
                "SELECT agent_id FROM execution WHERE task_id=? AND fencing_token=?",
                (d["task_id"], d["fence"]),
            ).fetchone()
            deps.append(
                {
                    "task_id": d["task_id"],
                    "key": d["child_key"],
                    "agent_id": ex["agent_id"] if ex else None,
                    "status": d["status"],
                    "result": (d["result"] or d["error"] or "")[:DEPENDENCY_RESULT_CHARS],
                }
            )
        dep_ids = [d["task_id"] for d in deps]
        ids = [t["task_id"], *dep_ids]
        marks = ",".join("?" * len(ids))
        handoffs = [
            {
                "agent_message_id": m["agent_message_id"],
                "sender": m["sender"],
                "type": m["type"],
                "task_id": m["task_id"],
                "payload": m["payload"][:HANDOFF_CHARS],
            }
            for m in c.execute(
                f"SELECT * FROM agent_message WHERE task_id IN ({marks}) AND conversation_id=?"
                " AND (receiver IS NULL OR receiver=?) AND type IN ('handoff','finding','answer','result','note')"
                " ORDER BY agent_message_id DESC LIMIT 10",
                (*ids, cid, agent_id),
            ).fetchall()
        ]
        return {
            "conversation_id": cid,
            "project": t["project"],
            "summary": summary,
            "recent_messages": recent,
            "dependency_results": deps,
            "handoffs": list(reversed(handoffs)),
            **tl,
        }

    # ---- what the worker reports about its context ---------------------------------------------

    def record_context_report(
        self,
        execution_id: int,
        task_id: int,
        conversation_id: int,
        agent_id: str,
        project: str | None,
        ctx: dict,
    ) -> int:
        """Store the provenance rows and project documents a worker reported for one execution.
        Rows naming another project than the task's are dropped (and audited): a worker cannot
        attribute context to a project the task does not belong to."""
        n = 0
        with self.tx() as c:
            now = self.now()
            for p in (ctx.get("provenance") or [])[:100]:
                if p.get("source_kind") not in PROVENANCE_KINDS:
                    continue
                if p.get("project") not in (None, project):
                    self.audit(
                        agent_id,
                        "context.provenance",
                        "dropped",
                        entity=f"execution:{execution_id}",
                        metadata={"reason": "other project", "project": str(p.get("project"))[:100]},
                    )
                    continue
                c.execute(
                    "INSERT INTO context_provenance (execution_id, task_id, conversation_id, agent_id, project,"
                    " source_kind, source_ref, revision, content_sha256, bytes_used, truncated, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        execution_id,
                        task_id,
                        conversation_id,
                        agent_id,
                        project if p.get("project") else None,
                        p["source_kind"],
                        str(p.get("source_ref") or "")[:500],
                        p.get("revision"),
                        p.get("content_sha256"),
                        int(p.get("bytes_used") or 0),
                        1 if p.get("truncated") else 0,
                        now,
                    ),
                )
                n += 1
            if ctx.get("documents"):
                # Worker-supplied CONTEXT.md / DECISIONS.md content is never stored (review
                # P4-MEDIUM): the coordinator reads those files itself from the authoritative bare
                # repo (record_project_documents). The worker's claimed revision stays in the
                # provenance rows above, as diagnostics only.
                self.audit(
                    agent_id,
                    "context.documents",
                    "ignored",
                    entity=f"execution:{execution_id}",
                    metadata={"reason": "worker-reported project documents are not authoritative"},
                )
        return n

    def record_project_documents(self, project: str, result: dict) -> int:
        """Store CONTEXT.md / DECISIONS.md as the coordinator read them from the authoritative bare
        repo's main (`harbor-merge project-docs`). reported_by is always 'coordinator'; this is
        the only writer of project_document and project.context_revision. Returns rows added."""
        rev = result.get("revision")
        if self.project(project) is None or not isinstance(rev, str) or not _SHA_RE.fullmatch(rev):
            return 0
        n = 0
        with self.tx() as c:
            now = self.now()
            present = set()
            for d in (result.get("documents") or [])[:10]:
                path, content = d.get("path"), d.get("content")
                if path not in _DOC_PATHS or not isinstance(content, str):
                    continue
                present.add(path)
                content = content[:DOCUMENT_MAX]
                digest = d.get("sha256")
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    digest = _sha256(content)
                cur = c.execute(
                    "INSERT OR IGNORE INTO project_document (project, path, revision, content_sha256, content,"
                    " reported_by, created_at) VALUES (?,?,?,?,?,'coordinator',?)",
                    (project, path, rev, digest, content, now),
                )
                n += cur.rowcount
            for path, kind in _DOC_PATHS.items():  # removed from main: no longer searchable
                if path not in present:
                    c.execute("DELETE FROM search_doc WHERE doc_key=?", (f"{kind}:{project}:{path}",))
            c.execute("UPDATE project SET context_revision=? WHERE name=?", (rev, project))
        return n

    def provenance_for(self, execution_id: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM context_provenance WHERE execution_id=? ORDER BY provenance_id", (execution_id,)
        )

    def provenance_for_conversation(self, conversation_id: int, limit: int = 20) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM context_provenance WHERE conversation_id=? ORDER BY provenance_id DESC LIMIT ?",
            (conversation_id, limit),
        )

    def latest_summary(self, conversation_id: int) -> sqlite3.Row | None:
        return self.one(
            "SELECT * FROM conversation_summary WHERE conversation_id=? ORDER BY summary_id DESC LIMIT 1",
            (conversation_id,),
        )

    def add_artifacts(self, task_id: int, execution_id: int, creator: str, artifacts: list[dict]) -> None:
        with self.tx() as c:
            for a in artifacts[:50]:
                path, h = str(a.get("path") or "")[:500], str(a.get("sha256") or "")
                if not path or not re.fullmatch(r"[0-9a-f]{64}", h):
                    continue
                prev = c.execute(
                    "SELECT MAX(version) AS v FROM artifact WHERE task_id=? AND path_ref=?", (task_id, path)
                ).fetchone()
                c.execute(
                    "INSERT INTO artifact (task_id, execution_id, path_ref, content_hash, version, creator, created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (task_id, execution_id, path, h, int(prev["v"] or 0) + 1, creator, self.now()),
                )

    # ---- search ---------------------------------------------------------------------------------

    def fts5_available(self) -> bool:
        cached = getattr(self, "_fts5", None)
        if cached is not None:
            return cached
        try:
            with self._lock:
                self.conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp._fts5_probe USING fts5(x)")
                self.conn.execute("DROP TABLE IF EXISTS temp._fts5_probe")
            ok = True
        except sqlite3.OperationalError:
            ok = False
        self._fts5 = ok
        return ok

    def ensure_search(self) -> str:
        """Create the FTS5 index over search_doc (and its sync triggers) when this SQLite has FTS5;
        otherwise search uses LIKE. Returns 'fts5' or 'like'."""
        with self._lock:
            has = self.one("SELECT 1 FROM sqlite_master WHERE name='search_fts'") is not None
            if not self.fts5_available():
                if has:  # restored onto a build without FTS5: keep search_doc writable
                    for trig in ("search_doc_ai", "search_doc_ad", "search_doc_au"):
                        self.conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
                return "like"
            if not has:
                with self.tx() as c:
                    c.execute(
                        "CREATE VIRTUAL TABLE search_fts USING fts5(body, content='search_doc',"
                        " content_rowid='rowid', tokenize='unicode61')"
                    )
                    c.execute(
                        "CREATE TRIGGER search_doc_ai AFTER INSERT ON search_doc BEGIN"
                        " INSERT INTO search_fts(rowid, body) VALUES (new.rowid, new.body); END"
                    )
                    c.execute(
                        "CREATE TRIGGER search_doc_ad AFTER DELETE ON search_doc BEGIN"
                        " INSERT INTO search_fts(search_fts, rowid, body) VALUES ('delete', old.rowid, old.body); END"
                    )
                    c.execute(
                        "CREATE TRIGGER search_doc_au AFTER UPDATE ON search_doc BEGIN"
                        " INSERT INTO search_fts(search_fts, rowid, body) VALUES ('delete', old.rowid, old.body);"
                        " INSERT INTO search_fts(rowid, body) VALUES (new.rowid, new.body); END"
                    )
                    c.execute("INSERT INTO search_fts(search_fts) VALUES ('rebuild')")
            return "fts5"

    def _mark(self, c: sqlite3.Connection, source: str, default: str = "") -> str:
        row = c.execute("SELECT mark FROM search_watermark WHERE source=?", (source,)).fetchone()
        return row["mark"] if row else default

    def _set_mark(self, c: sqlite3.Connection, source: str, mark: str) -> None:
        c.execute(
            "INSERT INTO search_watermark (source, mark) VALUES (?, ?) ON CONFLICT (source) DO UPDATE SET"
            " mark=excluded.mark",
            (source, mark),
        )

    @staticmethod
    def _put(c: sqlite3.Connection, key: str, kind: str, ref: Any, created: str, body: str, **meta) -> None:
        c.execute(
            "INSERT INTO search_doc (doc_key, kind, ref_id, task_id, conversation_id, project, telegram_message_id,"
            " created_at, body) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (doc_key) DO UPDATE SET"
            " ref_id=excluded.ref_id, created_at=excluded.created_at, task_id=excluded.task_id, conversation_id=excluded.conversation_id, project=excluded.project,"
            " telegram_message_id=excluded.telegram_message_id, body=excluded.body",
            (
                key,
                kind,
                str(ref),
                meta.get("task_id"),
                meta.get("conversation_id"),
                meta.get("project"),
                meta.get("telegram_message_id"),
                created,
                body[:20_000],
            ),
        )

    def _origin_message_id(self, c: sqlite3.Connection, task_id: int) -> int | None:
        """The Telegram message a task came from (the user's message), else its first reply."""
        seen: set[int] = set()
        tid: int | None = task_id
        while tid is not None and tid not in seen:
            seen.add(tid)
            row = c.execute(
                "SELECT telegram_message_id FROM message WHERE task_id=? AND direction='in'"
                " AND telegram_message_id IS NOT NULL ORDER BY message_id LIMIT 1",
                (tid,),
            ).fetchone()
            if row is not None:
                return int(row["telegram_message_id"])
            t = c.execute(
                "SELECT spawned_by, track_id, parent_task_id FROM task WHERE task_id=?", (tid,)
            ).fetchone()
            if t is None:
                break
            nxt = t["spawned_by"] or t["parent_task_id"]
            if nxt is None and t["track_id"] is not None:
                tr = c.execute(
                    "SELECT origin_task_id FROM change_track WHERE track_id=?", (t["track_id"],)
                ).fetchone()
                nxt = tr["origin_task_id"] if tr else None
            tid = nxt
        row = c.execute(
            "SELECT telegram_message_id FROM message WHERE task_id=? AND telegram_message_id IS NOT NULL"
            " ORDER BY message_id LIMIT 1",
            (task_id,),
        ).fetchone()
        return int(row["telegram_message_id"]) if row else None

    def sync_search(self) -> int:
        """Bring search_doc up to date incrementally (append-only sources by id, tasks and change
        tracks by updated_at). Cheap when nothing changed. Returns the rows written."""
        n = 0
        with self.tx() as c:
            mark = int(self._mark(c, "message", "0"))
            rows = c.execute(
                "SELECT m.*, v.project_id AS conv_project, v.topic_key FROM message m JOIN conversation v"
                " ON v.conversation_id=m.conversation_id WHERE m.message_id>? ORDER BY m.message_id LIMIT 5000",
                (mark,),
            ).fetchall()
            for r in rows:
                proj = (
                    r["topic_key"][len("project:") :]
                    if (r["topic_key"] or "").startswith("project:")
                    else None
                )
                self._put(
                    c,
                    f"message:{r['message_id']}",
                    "message",
                    r["message_id"],
                    r["created_at"],
                    r["text"],
                    task_id=r["task_id"],
                    conversation_id=r["conversation_id"],
                    project=proj,
                    telegram_message_id=r["telegram_message_id"],
                )
                mark = max(mark, int(r["message_id"]))
                n += 1
            self._set_mark(c, "message", str(mark))

            tmark = self._mark(c, "task")
            rows = c.execute(
                "SELECT * FROM task WHERE updated_at>=? ORDER BY updated_at LIMIT 5000", (tmark,)
            ).fetchall()
            for t in rows:
                tg = self._origin_message_id(c, t["task_id"])
                meta = dict(
                    task_id=t["task_id"],
                    conversation_id=t["conversation_id"],
                    project=t["project"],
                    telegram_message_id=tg,
                )
                body = " ".join(
                    x
                    for x in (
                        f"task {t['task_id']:04d} {t['kind']} {t['status']}",
                        f"project {t['project']}" if t["project"] else "",
                        f"branch {t['branch']}" if t["branch"] else "",
                        t["prompt"][:4000],
                        (t["result"] or "")[:4000],
                        (t["error"] or "")[:500],
                    )
                    if x
                )
                self._put(c, f"task:{t['task_id']}", "task", t["task_id"], t["created_at"], body, **meta)
                shas = [s for s in (t["commit_sha"], t["base_sha"], t["review_sha"]) if s]
                if shas:
                    self._put(
                        c,
                        f"commit:task:{t['task_id']}",
                        "commit",
                        t["commit_sha"] or t["review_sha"],
                        t["updated_at"],
                        f"commit {' '.join(shas)} branch {t['branch'] or '-'} task {t['task_id']:04d} {t['kind']}",
                        **meta,
                    )
                tmark = max(tmark, t["updated_at"])
                n += 1
            self._set_mark(c, "task", tmark)

            cmark = self._mark(c, "change_track")
            for tr in c.execute(
                "SELECT * FROM change_track WHERE updated_at>=? ORDER BY updated_at LIMIT 5000", (cmark,)
            ).fetchall():
                shas = [s for s in (tr["head_sha"], tr["merged_sha"]) if s]
                self._put(
                    c,
                    f"commit:track:{tr['track_id']}",
                    "commit",
                    tr["merged_sha"] or tr["head_sha"],
                    tr["updated_at"],
                    f"change {tr['change_id']} {tr['state']} branch {tr['branch']} commit {' '.join(shas)}"
                    f" author {tr['author_agent']} task {tr['origin_task_id']:04d}",
                    task_id=tr["origin_task_id"],
                    conversation_id=tr["conversation_id"],
                    project=tr["project"],
                    telegram_message_id=self._origin_message_id(c, tr["origin_task_id"]),
                )
                cmark = max(cmark, tr["updated_at"])
                n += 1
            self._set_mark(c, "change_track", cmark)

            rmark = int(self._mark(c, "review_report", "0"))
            for r in c.execute(
                "SELECT r.*, t.conversation_id, t.project FROM review_report r JOIN task t ON t.task_id=r.task_id"
                " WHERE r.report_id>? ORDER BY r.report_id LIMIT 5000",
                (rmark,),
            ).fetchall():
                self._put(
                    c,
                    f"commit:review:{r['report_id']}",
                    "commit",
                    r["sha"],
                    r["created_at"],
                    f"review commit {r['sha']} branch {r['review_branch']} {r['verdict']} by {r['agent_id']}"
                    f" task {r['task_id']:04d} {(r['summary'] or '')[:2000]}",
                    task_id=r["task_id"],
                    conversation_id=r["conversation_id"],
                    project=r["project"],
                    telegram_message_id=self._origin_message_id(c, r["task_id"]),
                )
                rmark = max(rmark, int(r["report_id"]))
                n += 1
            self._set_mark(c, "review_report", str(rmark))

            dmark = self._mark(c, "project_document")
            for d in c.execute(
                "SELECT d.* FROM project_document d JOIN project p ON p.name=d.project"
                " AND p.context_revision=d.revision WHERE d.created_at>=? AND d.reported_by='coordinator'"
                " ORDER BY d.created_at LIMIT 1000",
                (dmark,),
            ).fetchall():
                # one row per (project, file): the latest main revision the coordinator read
                # replaces older ones
                kind = _DOC_PATHS.get(d["path"], "context")
                self._put(
                    c,
                    f"{kind}:{d['project']}:{d['path']}",
                    kind,
                    d["revision"],
                    d["created_at"],
                    f"{d['path']} on main at {d['revision']}\n{d['content']}",
                    project=d["project"],
                )
                dmark = max(dmark, d["created_at"])
                n += 1
            self._set_mark(c, "project_document", dmark)

            for source, sql, fmt in (
                (
                    "artifact",
                    "SELECT a.*, t.conversation_id, t.project FROM artifact a JOIN task t ON t.task_id=a.task_id"
                    " WHERE a.artifact_id>? ORDER BY a.artifact_id LIMIT 5000",
                    lambda r: (
                        f"artifact:{r['artifact_id']}",
                        "artifact",
                        r["artifact_id"],
                        f"artifact {r['path_ref']} v{r['version']} sha256 {r['content_hash']}"
                        f" by {r['creator']} task {r['task_id']:04d}",
                    ),
                ),
                (
                    "conversation_summary",
                    "SELECT s.*, NULL AS task_id, NULL AS project FROM conversation_summary s"
                    " WHERE s.summary_id>? ORDER BY s.summary_id LIMIT 5000",
                    lambda r: (
                        f"summary:{r['summary_id']}",
                        "summary",
                        r["summary_id"],
                        f"summary of session {r['from_session_id']}\n{r['summary']}",
                    ),
                ),
                (
                    "agent_message",
                    "SELECT * FROM agent_message WHERE agent_message_id>? ORDER BY agent_message_id LIMIT 5000",
                    lambda r: (
                        f"agent_message:{r['agent_message_id']}",
                        "agent_message",
                        r["agent_message_id"],
                        f"{r['type']} from {r['sender']} to {r['receiver'] or 'any'} {r['payload'][:4000]}",
                    ),
                ),
            ):
                pk = {
                    "artifact": "artifact_id",
                    "conversation_summary": "summary_id",
                    "agent_message": "agent_message_id",
                }[source]
                mark = int(self._mark(c, source, "0"))
                for r in c.execute(sql, (mark,)).fetchall():
                    key, kind, ref, body = fmt(r)
                    tid = r["task_id"]
                    self._put(
                        c,
                        key,
                        kind,
                        ref,
                        r["created_at"],
                        body,
                        task_id=tid,
                        conversation_id=r["conversation_id"],
                        project=r["project"],
                        telegram_message_id=self._origin_message_id(c, tid) if tid else None,
                    )
                    mark = max(mark, int(r[pk]))
                    n += 1
                self._set_mark(c, source, str(mark))
        return n

    def search(self, query: str, limit: int = 10) -> tuple[list[sqlite3.Row], str]:
        """Exact-text search (FTS5 token-prefix match when available, else LIKE substrings; every
        term must match) with metadata filters `project:<name>`, `kind:<kind>` and
        `since:YYYY-MM-DD`. Returns (rows, mode)."""
        mode = self.ensure_search()
        self.sync_search()
        terms, where, params = [], [], []
        for word in query.split()[:12]:
            m = _FILTER_RE.match(word)
            if m and m.group(1) == "project":
                where.append("d.project=?")
                params.append(m.group(2).lower())
            elif m and m.group(1) == "kind" and m.group(2).lower() in SEARCH_KINDS:
                where.append("d.kind=?")
                params.append(m.group(2).lower())
            elif m and m.group(1) == "since" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", m.group(2)):
                where.append("d.created_at>=?")
                params.append(m.group(2))
            else:
                terms.append(word[:100])
        if not terms and not where:
            return [], mode
        if mode == "fts5" and terms:
            match = " AND ".join('"%s"*' % t.replace('"', '""') for t in terms)
            sql = (
                "SELECT d.* FROM search_fts f JOIN search_doc d ON d.rowid=f.rowid WHERE search_fts MATCH ?"
                + "".join(" AND " + w for w in where)
                + " ORDER BY bm25(search_fts), d.created_at DESC LIMIT ?"
            )
            try:
                return self.query(sql, (match, *params, limit)), mode
            except sqlite3.OperationalError:
                mode = "like"  # a query FTS5 cannot parse: fall back to substrings
        clauses = list(where)
        lp: list[Any] = list(params)
        for t in terms:
            clauses.append("d.body LIKE ? ESCAPE '\\'")
            lp.append("%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        sql = (
            "SELECT d.* FROM search_doc d WHERE "
            + " AND ".join(clauses)
            + " ORDER BY d.created_at DESC LIMIT ?"
        )
        return self.query(sql, (*lp, limit)), "like"
