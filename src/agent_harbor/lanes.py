"""Task 0130 (WP1, chat experience design 3.2): the chat lane.

A turn the owner is waiting for is a task in lane 'chat' with priority 0. A second worker process on
the mini, agent id `mini-chat` (LaunchAgent com.agentharbor.chat, `agent-harbor worker --lane
chat`), leases only those, through a long-poll that the coordinator wakes the moment such a task
is committed. `mini-chat` is a LANE of Shelly, not a new agent: it is not in agents.json or
KNOWN_AGENTS (routing, /status rows, explicit targets and hints are unchanged), its Claude sessions
are Shelly's (the session table is keyed on the host agent, so a turn resumes the same Claude
session whichever of the two processes runs it), and its lease carries Shelly's identity.

The batch worker (`mini-worker`) leases batch work first by priority, and takes a chat-lane task
only when the lane is not live: `mini-chat` has not heartbeated for LANE_STALE_S, or it said it is
holding back (memory pressure), or the `chat_lane` switch is off. So chat still works when the lane
is down, and rollback to code without lanes just leaves the tasks to the old FIFO worker.

Pure helpers plus `LaneWaker` (thread-safe wake-up of long-polling lease requests). No model
calls, no I/O besides the switches file and the database handed in.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta

log = logging.getLogger("agent_harbor.lanes")

CHAT = "chat"
BATCH = "batch"
LANES = (BATCH, CHAT)
CHAT_PRIORITY = 0  # a turn he is waiting for
DEFAULT_PRIORITY = 10  # the column default (migration 0052)
CHAT_LANE_AGENT = "mini-chat"
# lane agent -> the worker identity whose machine, sessions and persona it shares
LANE_HOSTS: dict[str, str] = {CHAT_LANE_AGENT: "mini-worker"}
LANE_OF_AGENT: dict[str, str] = {CHAT_LANE_AGENT: CHAT}
LANE_STALE_S = 60  # the batch worker takes chat work after this long without a lane heartbeat
HOLD_S = 60  # a "holding back" report (memory pressure) lasts this long unless renewed
HOLD_KEY = "lane_hold_until"  # agent.capabilities key (ISO time), set by the lane's hold report
MAX_WAIT_S = 30.0  # longest long-poll the API accepts
SWITCH = "chat_lane"
HANDOFF_KEY = "handoff"  # task 0142: child_key of a hand-over between agents (worker/handoff.py)


def host_of(agent_id: str | None) -> str | None:
    """The worker identity an agent id runs as: `mini-chat` -> `mini-worker`; others unchanged."""
    if agent_id is None:
        return None
    return LANE_HOSTS.get(agent_id, agent_id)


def lane_agents_of(host: str) -> tuple[str, ...]:
    return tuple(a for a, h in LANE_HOSTS.items() if h == host)


def is_lane_agent(agent_id: str | None) -> bool:
    return agent_id in LANE_HOSTS


def switch_on() -> bool:
    """The `chat_lane` switch (awareness.json; missing = on). Never raises."""
    try:
        from agent_harbor.awareness import switches

        return switches.enabled(SWITCH)
    except Exception:  # noqa: BLE001 - an unreadable switch file keeps the documented default (on)
        return True


def submit_fields(kind: str) -> tuple[str, int]:
    """(lane, priority) for a task created because the owner wrote something and waits for it.

    chat / plan: lane 'chat', priority 0 (switch off: lane 'batch', priority 0, so the batch worker
    still serves it first, as the design's rollback says). dev and anything else: lane 'batch',
    priority 0 (deviation from design 3.2, which put dev-from-chat in the chat lane: a dev task
    runs for many minutes and would hold the lane's single Claude slot; it still jumps the batch
    queue)."""
    if kind in ("chat", "plan") and switch_on():
        return CHAT, CHAT_PRIORITY
    return BATCH, CHAT_PRIORITY


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        from agent_harbor.db.repository import parse_iso

        return parse_iso(ts)
    except (ValueError, TypeError):
        return None


def lane_live(c, lane_agent: str, now: datetime) -> bool:
    """True when `lane_agent` is serving its lane: registered, heartbeat within LANE_STALE_S, not
    holding back, and the switch on. `c` is a sqlite3 connection (inside lease_next's transaction)."""
    if not switch_on():
        return False
    row = c.execute(
        "SELECT last_heartbeat, capabilities FROM agent WHERE agent_id=?", (lane_agent,)
    ).fetchone()
    if row is None:
        return False
    hb = _parse(row["last_heartbeat"])
    if hb is None or now - hb > timedelta(seconds=LANE_STALE_S):
        return False
    import json

    try:
        caps = json.loads(row["capabilities"] or "{}")
    except ValueError:
        caps = {}
    until = _parse(caps.get(HOLD_KEY)) if isinstance(caps, dict) else None
    return not (until is not None and now < until)


def hold(db, agent_id: str, reason: str, seconds: int = HOLD_S) -> str:
    """The lane says it cannot take work now (memory pressure): the batch worker serves its lane
    until the hold expires or the lane asks for work again. Returns the ISO end time."""
    from agent_harbor.db.repository import iso

    until = iso(db.clock() + timedelta(seconds=seconds))
    db.set_capability(agent_id, HOLD_KEY, until)
    db.audit(agent_id, "lane.hold", "ok", entity=f"agent:{agent_id}", metadata={"reason": reason[:200]})
    return until


def release(db, agent_id: str) -> None:
    """The lane asks for work again: drop its hold (no write when there is none)."""
    if db.capabilities(agent_id).get(HOLD_KEY):
        db.set_capability(agent_id, HOLD_KEY, None)


class LaneWaker:
    """Wakes long-polling lease requests when a task is committed.

    `notify(lane)` may be called from any thread (the gateway's handler thread, the API's event
    loop, a test thread); each waiting request registered an asyncio.Event on its own loop, set
    with call_soon_threadsafe. A request registers BEFORE its first lease attempt, so a task
    committed between that attempt and the wait is never missed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self.notified = 0  # count, for status lines and tests

    def register(self, lanes: tuple[str, ...]) -> tuple[asyncio.Event, list]:
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        entry = (loop, ev)
        with self._lock:
            for lane in lanes:
                self._waiters.setdefault(lane, set()).add(entry)
        return ev, [(lane, entry) for lane in lanes]

    def unregister(self, handles: list) -> None:
        with self._lock:
            for lane, entry in handles:
                self._waiters.get(lane, set()).discard(entry)

    def waiting(self, lane: str) -> int:
        with self._lock:
            return len(self._waiters.get(lane, ()))

    def notify(self, lane: str) -> None:
        with self._lock:
            self.notified += 1
            entries = list(self._waiters.get(lane, ()))
        for loop, ev in entries:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:  # that request's loop is closed: it is gone anyway
                pass


def lanes_for(agent_id: str) -> tuple[str, ...]:
    """The lanes whose new tasks wake this agent's long-poll."""
    lane = LANE_OF_AGENT.get(agent_id)
    return (lane,) if lane else LANES
