"""Coordinator API for the engine MCP tool (W14; the design notes, the design notes).

The engine tool (tools/engine/server.py) runs inside a worker's Claude session. It never sees the
worker's bearer token: the coordinator hands each leased chat task on an engine worker an **engine
ticket** in the lease,

    ticket = "<execution_id>.<fencing_token>.<hex HMAC-SHA256(worker token, 'harbor-engine:<eid>:<fence>')>"

which the worker puts in that session's environment (worker/engine_session.py). A ticket is good
only for engine calls, only for that execution, and only while its lease is current (same
fencing check as /progress): when the run ends, is superseded or cancelled, the ticket is dead.
Stateless: no table, nothing to clean up; the coordinator re-derives the MAC from its token map.
Honest limit (OPERATIONS 0.6 trust level): a session runs as the worker's user and could read the
worker token from the Keychain itself; the ticket keeps the token out of the session and binds
every call to one task, so the coordinator knows the origin.

POST /engine/v1/call   header X-Harbor-Engine-Ticket, body {"op", "args", "request_id"}
  -> EngineDesk.call(context from the task, op, args): the result JSON (ok, refused, ambiguous,
     needs_approval). Outside /v1, so the bearer middleware does not apply; the source allowlist
     (loopback/LAN/tailnet) still does, and the ticket is the authentication.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from agent_harbor.db.repository import LeaseRejected
from agent_harbor.engine.act import ACT_CLASS, ENGINE_AGENTS

log = logging.getLogger("agent_harbor.engine.api")

TICKET_HEADER = "x-harbor-engine-ticket"
PATH = "/engine/v1/call"
_TICKET_RE = re.compile(r"([0-9]{1,12})\.([0-9]{1,12})\.([0-9a-f]{64})")


def ticket_mac(token: str, execution_id: int, fencing_token: int) -> str:
    msg = f"harbor-engine:{int(execution_id)}:{int(fencing_token)}".encode()
    return hmac.new(token.encode(), msg, hashlib.sha256).hexdigest()


def make_ticket(token: str, execution_id: int, fencing_token: int) -> str:
    return f"{int(execution_id)}.{int(fencing_token)}.{ticket_mac(token, execution_id, fencing_token)}"


def parse_ticket(text: str | None) -> tuple[int, int, str] | None:
    m = _TICKET_RE.fullmatch((text or "").strip())
    return (int(m.group(1)), int(m.group(2)), m.group(3)) if m else None


def tokens_by_agent(worker_tokens: dict[str, str]) -> dict[str, str]:
    return {agent: tok for tok, agent in worker_tokens.items() if tok}


def lease_fields(service, agent: str, lease: dict | None, worker_tokens: dict[str, str]) -> dict | None:
    """Add `engine` to a chat lease on an engine worker: the ticket, and `act` for a restricted act
    task (the worker then gives the session only the engine and ask tools). Other leases unchanged:
    dev, review, plan, local sessions and the MacBook never get the engine tool (fail closed)."""
    if not lease or agent not in ENGINE_AGENTS or lease.get("kind") != "chat":
        return lease
    # task 0050: a W15 email-path step (required capability engine_email) carries its own
    # `engine` lease data and runs no tool session: no ticket, and never overwrite that data
    # task 0054 (W20): the same for a web job step (engine_web)
    if lease.get("required_capability") in ("engine_email", "engine_web") or "engine" in lease:
        return lease
    tok = tokens_by_agent(worker_tokens).get(agent)
    if not tok:
        return lease
    t = service.db.task(lease["task_id"])
    act = t is not None and t["capability_class"] == ACT_CLASS
    return lease | {
        "engine": {"ticket": make_ticket(tok, lease["execution_id"], lease["fencing_token"]), "act": act}
    }


class EngineCallIn(BaseModel):
    op: str = Field(pattern=r"^[a-z_]{1,40}$")
    args: dict = Field(default_factory=dict)
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,80}$")


def register(app: FastAPI, service, worker_tokens: dict[str, str]) -> None:
    by_agent = tokens_by_agent(worker_tokens)
    db = service.db

    @app.post(PATH)
    async def engine_call(body: EngineCallIn, request: Request) -> dict:
        client = request.client.host if request.client else "?"
        parsed = parse_ticket(request.headers.get(TICKET_HEADER))
        if parsed is None:
            db.audit(
                f"api:{client}", "engine.call", "rejected", metadata={"reason": "no or malformed ticket"}
            )
            raise HTTPException(status_code=401, detail="engine ticket required")
        eid, fence, mac = parsed
        e = db.one("SELECT * FROM execution WHERE execution_id=?", (eid,))
        agent = e["agent_id"] if e is not None else None
        tok = by_agent.get(agent) if agent else None
        # constant-time compare; an unknown execution compares against a dummy so timing says nothing
        expected = ticket_mac(tok or "x" * 64, eid, fence)
        if e is None or tok is None or not hmac.compare_digest(mac, expected):
            db.audit(f"api:{client}", "engine.call", "rejected", metadata={"reason": "bad ticket"})
            raise HTTPException(status_code=401, detail="bad engine ticket")
        if agent not in ENGINE_AGENTS:
            db.audit(agent, "engine.call", "rejected", metadata={"reason": "not an engine worker"})
            raise HTTPException(status_code=403, detail="engine calls only from the mini worker")
        try:
            db.check_lease(agent, eid, fence)
        except LeaseRejected as exc:
            db.audit(
                agent, "engine.call", "rejected", entity=f"execution:{eid}", metadata={"reason": str(exc)}
            )
            raise HTTPException(status_code=409, detail=f"lease rejected: {exc}") from None
        task = db.task(e["task_id"])
        if task is None or task["kind"] != "chat":
            raise HTTPException(status_code=403, detail="engine calls only from chat tasks")
        desk = service.engine_desk
        ctx = desk.context_for_task(agent, task)
        res = desk.call(ctx, body.op, body.args, body.request_id)
        return res.to_json()
