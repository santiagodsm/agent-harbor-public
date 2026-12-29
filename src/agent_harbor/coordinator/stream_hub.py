"""Task 0134 (WP5, chat experience design 4.3): live text of running chat turns, in memory.

    worker (worker/stream.py StreamPoster) --POST /v1/executions/{id}/stream--> StreamHub
    StreamHub --changed event--> gateway draft loop (gateway/drafts.py) --> Telegram drafts / edits

Nothing here is persisted: a stream is a preview. The final reply still comes through /complete and
the outbox. The coordinator and the gateway share one asyncio loop (coordinator/main.py), so the
hub's `changed` event is an asyncio.Event set from the endpoint and awaited by the draft loop.

Stop (design 4.3): `stop_task(task_id)` is called by the stop paths (service.stop_text/cancel_text,
the draft's stop control, the [Stop] button). The next stream post of that task's execution gets
409 "stopped" at once (no database read), and the worker kills the process group / cancels its API
stream. The task itself is cancelled through the usual cancel path, so progress reports and a late
/complete are refused too.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from agent_harbor.db.repository import LeaseRejected

log = logging.getLogger("agent_harbor.stream_hub")

MAX_TEXT = 8000
MAX_STATUS = 200
LEASE_RECHECK_S = 2.0  # the lease is re-checked in SQLite at most this often per execution
IDLE_DROP_S = 900.0  # a stream with no post for this long is forgotten (worker died)
STOP_MEMORY_S = 600.0  # stopped task ids are remembered this long


@dataclass
class StreamState:
    execution_id: int
    task_id: int
    chat_id: int
    thread_id: int | None
    seq: int = 0
    text: str = ""
    status: str | None = None
    done: bool = False
    started: float = field(default_factory=time.monotonic)
    updated: float = field(default_factory=time.monotonic)
    lease_checked: float = 0.0
    version: int = 0  # bumps on every accepted change (the draft loop compares it)


class StreamHub:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._by_exec: dict[int, StreamState] = {}
        self._stopped: dict[int, float] = {}  # task id -> when
        self.changed = asyncio.Event()

    # -- writes (endpoint) -------------------------------------------------------------------------

    def update(
        self,
        execution_id: int,
        task_id: int,
        chat_id: int,
        thread_id: int | None,
        seq: int,
        text: str | None,
        status: str | None,
        done: bool = False,
    ) -> StreamState:
        """Accept one post. Older or repeated `seq` values are ignored (posts can arrive out of
        order on a retry); the newest full text wins."""
        st = self._by_exec.get(execution_id)
        now = self.clock()
        if st is None:
            st = StreamState(execution_id, task_id, chat_id, thread_id, started=now, updated=now)
            # a new execution of the same task (retry, lease moved) replaces the old stream
            for eid, old in list(self._by_exec.items()):
                if old.task_id == task_id and eid != execution_id:
                    del self._by_exec[eid]
            self._by_exec[execution_id] = st
            st.version += 1
        st.updated = now
        if seq > st.seq:
            st.seq = seq
            new_text = (text or "")[:MAX_TEXT]
            new_status = (status or "").strip()[:MAX_STATUS] or None
            if new_text != st.text or new_status != st.status or (done and not st.done):
                st.text, st.status, st.done = new_text, new_status, st.done or done
                st.version += 1
        self.changed.set()
        return st

    def stop_task(self, task_id: int) -> None:
        self._stopped[int(task_id)] = self.clock()
        self.changed.set()

    def is_stopped(self, task_id: int) -> bool:
        return int(task_id) in self._stopped

    def drop_task(self, task_id: int) -> StreamState | None:
        """The final reply went out (or the turn ended): forget its stream."""
        found = None
        for eid, st in list(self._by_exec.items()):
            if st.task_id == task_id:
                found = self._by_exec.pop(eid)
        return found

    # -- reads (gateway) ---------------------------------------------------------------------------

    def for_task(self, task_id: int) -> StreamState | None:
        best = None
        for st in self._by_exec.values():
            if st.task_id == task_id and (best is None or st.execution_id > best.execution_id):
                best = st
        return best

    def for_execution(self, execution_id: int) -> StreamState | None:
        return self._by_exec.get(execution_id)

    def active(self) -> list[StreamState]:
        self.gc()
        return sorted(self._by_exec.values(), key=lambda s: s.execution_id)

    def gc(self) -> None:
        now = self.clock()
        for eid, st in list(self._by_exec.items()):
            if now - st.updated > IDLE_DROP_S:
                del self._by_exec[eid]
        for tid, at in list(self._stopped.items()):
            if now - at > STOP_MEMORY_S:
                del self._stopped[tid]


class StreamIn(BaseModel):
    fencing_token: int
    seq: int = Field(ge=0)
    text: str | None = Field(default=None, max_length=MAX_TEXT * 2)
    status: str | None = Field(default=None, max_length=MAX_STATUS * 2)
    done: bool = False


def _place(db, task_id: int) -> tuple[int, int | None] | None:
    t = db.task(task_id)
    if t is None:
        return None
    conv = db.conversation(t["conversation_id"])
    if conv is None:
        return None
    thread = conv["message_thread_id"]
    return int(conv["chat_id"]), (int(thread) if thread else None)


def streamable(task_row) -> bool:
    """A chat turn the owner is waiting for (design 4.3): kind chat in the chat lane, or created from
    his Telegram message. Never engine/preview/list-routing steps, onboarding or batch jobs."""
    if task_row is None or task_row["kind"] != "chat":
        return False
    keys = task_row.keys()
    if "capability_class" in keys and task_row["capability_class"] in ("awareness_preview", "list_routing"):
        return False
    # a plain chat requires 'chat'; anything else (engine_email, engine_web, onboard, ...) is a step
    if "required_capability" in keys and task_row["required_capability"] not in (None, "", "chat"):
        return False
    lane = task_row["lane"] if "lane" in keys else None
    return lane == "chat" or task_row["source_update_id"] is not None


def lease_fields(service, lease: dict | None) -> dict | None:
    """Add `stream: true` to the lease of a streamable chat turn while `stream_replies` is on. The
    worker then reads Claude's stream-json and posts the text as it is written."""
    from agent_harbor.awareness import switches

    if not lease or lease.get("kind") != "chat" or not switches.enabled("stream_replies"):
        return lease
    eng = lease.get("engine")
    if isinstance(eng, dict) and "mode" in eng:  # an engine step, never a chat turn
        return lease
    if lease.get("onboard"):
        return lease
    if not streamable(service.db.task(lease["task_id"])):
        return lease
    return lease | {"stream": True}


def register(app: FastAPI, service, worker_identity) -> None:
    """POST /v1/executions/{id}/stream (worker token; the lease holder only)."""
    hub: StreamHub = service.stream_hub
    db = service.db
    @app.post("/v1/executions/{execution_id}/stream")
    async def stream(execution_id: int, body: StreamIn, agent: str = Depends(worker_identity)) -> dict:
        st = hub.for_execution(execution_id)
        now = hub.clock()
        if st is not None and hub.is_stopped(st.task_id):
            raise HTTPException(status_code=409, detail="stopped")
        checked = st is None or now - st.lease_checked >= LEASE_RECHECK_S
        if checked:
            try:
                e = db.check_lease(agent, execution_id, body.fencing_token)
            except LeaseRejected as exc:
                if st is not None:
                    hub.drop_task(st.task_id)
                raise HTTPException(status_code=409, detail=f"stopped: {exc}") from None
            if ("stop_requested" in e.keys() and e["stop_requested"]) or hub.is_stopped(e["task_id"]):
                raise HTTPException(status_code=409, detail="stopped")
            if st is None:
                place = _place(db, int(e["task_id"]))
                if place is None:
                    raise HTTPException(status_code=409, detail="stopped: no conversation")
                chat_id, thread_id = place
                task_id = int(e["task_id"])
            else:
                chat_id, thread_id, task_id = st.chat_id, st.thread_id, st.task_id
        else:
            chat_id, thread_id, task_id = st.chat_id, st.thread_id, st.task_id
        st = hub.update(
            execution_id, task_id, chat_id, thread_id, body.seq, body.text, body.status, body.done
        )
        if checked:
            st.lease_checked = now
        return {"ok": True}
