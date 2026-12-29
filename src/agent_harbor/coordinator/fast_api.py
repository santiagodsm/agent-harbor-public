"""Coordinator side of the chat lane's API fast path (task 0135 WP6, the design notes, 7).

Rule 1 holds: the coordinator never calls a model. It only gives the chat lane what the fast path
needs and records what the fast path spent:

1. `lease_fields`: a chat lease for the chat lane (mini-chat) gains
       lease["fast"] = {"budget": {...}, "history": [...], "attachment": ..., "project_topic": bool}
   - budget: the budget guard's verdict (WP7, `usage.budget`). Missing (WP7 not installed, an
     error) = no `budget` key = the worker does not run the fast path (the API key is shared with
     other apps, so this guard is the only cap: fail closed).
   - history: the shared conversation store (`message` table, the /new floors applied), last 32
     messages (16 turns), 1,200 characters each, oldest first, without the current message.
   - attachment: the current message's `attachment_json` (WP8), for the router.
   The whole key is left out while the `fast_path` switch is off.
2. `POST /v1/executions/{id}/llm_calls`: the lane reports each API call (tokens, model that
   answered, latency) right after it ends; each row goes to WP7's ledger
   (`usage.ledger.record_call`, path 'fast', cost_kind 'real'). The worker stops the fast path
   when this fails (no unrecorded spending).

WP7 contract used here (wired at integration, task 0138):
    usage.budget.status(db) -> BudgetStatus (fast_path_allowed, level, fraction)
    usage.ledger.record_call(db, *, path, model, cost_kind, usage=ledger.Usage(...), ...) -> int | None
      (published on task/0136 at 54d0c44; the token columns of CallIn travel as `usage`)
Integration: if WP7's names differ, change only `_budget_state` and `_record`.
"""

from __future__ import annotations

import json
import logging
import sqlite3

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from agent_harbor import lanes

log = logging.getLogger("agent_harbor.coordinator.fast_api")

HISTORY_MESSAGES = 32  # 16 turns (design 5.2)
HISTORY_CHARS = 1200


# ---- WP7 adapter ------------------------------------------------------------------------------------


def _budget_state(db) -> dict | None:
    """WP7's guard verdict, or None when the guard is unavailable (never raises)."""
    try:
        from agent_harbor.usage import budget  # type: ignore[attr-defined]

        # task 0138: WP7's published guard. Coordinator side = budget.status(db) (one SUM over this
        # month's real ledger rows), read fresh at every chat-lane lease, so a crossing of 100 %
        # stops the very next turn. Raises on a DB error -> None below -> no fast path (fail closed).
        bs = budget.status(db)
        st = {
            "allowed": bool(bs.fast_path_allowed),
            "reason": "ok" if bs.fast_path_allowed else f"budget reached ({bs.level}, {bs.fraction:.0%})",
            "level": bs.level,
            "fraction": bs.fraction,
        }
    except Exception as e:  # noqa: BLE001 - ImportError (WP7 missing) or any guard failure
        log.warning("budget guard unavailable (%s): the fast path stays off", type(e).__name__)
        return None
    if not isinstance(st, dict) or not isinstance(st.get("allowed"), bool):
        log.warning("budget guard answered %r: the fast path stays off", type(st).__name__)
        return None
    return {k: v for k, v in st.items() if isinstance(v, (bool, int, float, str)) or v is None}


TOKEN_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_5m_tokens",
    "cache_write_1h_tokens", "web_searches",
)  # fmt: skip


def _record(db, row: dict) -> None:
    """One llm_call row through WP7's ledger (published contract, task/0136 54d0c44:
    `record_call(target, *, path, model, cost_kind, usage, ..., ts)`, cost computed from its dated
    price table, never raises, None = not recorded). Raises when the ledger is unavailable or the
    row was not recorded, so the worker stops the fast path."""
    from agent_harbor.usage import ledger  # type: ignore[attr-defined]

    fields = {k: v for k, v in row.items() if k not in TOKEN_FIELDS}
    fields["usage"] = ledger.Usage(**{k: row.get(k) for k in TOKEN_FIELDS})
    if ledger.record_call(db, **fields) is None:
        raise RuntimeError("ledger row not recorded")


# ---- lease ------------------------------------------------------------------------------------------


def _switch_on() -> bool:
    try:
        from agent_harbor.awareness import switches

        return switches.enabled("fast_path")
    except Exception:  # noqa: BLE001
        return False


def history(
    c: sqlite3.Connection, task_id: int, conversation_id: int, prompt: str
) -> tuple[list[dict], object]:
    """(history oldest first, the current message's attachment or None) from the `message` table,
    after this conversation's /new floors. The current turn's inbound message is left out."""
    conv = c.execute(
        "SELECT context_floor_message_id, context_floor_task_id FROM conversation WHERE conversation_id=?",
        (conversation_id,),
    ).fetchone()
    msg_floor = (conv["context_floor_message_id"] if conv is not None else None) or 0
    task_floor = (conv["context_floor_task_id"] if conv is not None else None) or 0
    cols = {r[1] for r in c.execute("PRAGMA table_info(message)")}
    att_col = ", attachment_json" if "attachment_json" in cols else ""
    rows = list(
        reversed(
            c.execute(
                f"SELECT message_id, direction, author, task_id, text{att_col} FROM message"
                " WHERE conversation_id=? AND message_id>? AND (task_id IS NULL OR task_id>?)"
                " ORDER BY message_id DESC LIMIT ?",
                (conversation_id, msg_floor, task_floor, HISTORY_MESSAGES + 4),
            ).fetchall()
        )
    )
    attachment = None
    cur = [r for r in rows if r["direction"] == "in" and r["task_id"] == task_id]
    if not cur:  # the inbound row may carry no task id: the newest inbound with the same text
        cur = [r for r in rows if r["direction"] == "in" and r["text"] == prompt][-1:]
    skip = {r["message_id"] for r in cur}
    for r in cur:
        if att_col and r["attachment_json"]:
            try:
                attachment = json.loads(r["attachment_json"])
            except ValueError:
                attachment = {"kind": "document"}  # unreadable: the router treats it as a document
    out = [
        {
            "role": "user" if r["direction"] == "in" else "assistant",
            "author": str(r["author"] or "")[:40],
            "text": str(r["text"] or "")[:HISTORY_CHARS],
        }
        for r in rows
        if r["message_id"] not in skip and r["task_id"] != task_id and str(r["text"] or "").strip()
    ]
    return out[-HISTORY_MESSAGES:], attachment


def lease_fields(service, agent: str, lease: dict | None) -> dict | None:
    """Add `fast` to a chat lease of the chat lane. Never raises (a failure = no fast path)."""
    if lease and lease.get("kind") == "chat" and not lease.get("engine"):
        # task 0141 (/model): every chat lease carries his model choice (both paths)
        try:
            from agent_harbor import chat_model

            lease = lease | {"chat_model": chat_model.lease_value(service.db)}
        except Exception:  # noqa: BLE001 - auto
            log.exception("chat model for task %s", lease.get("task_id"))
    if not lease or lease.get("kind") != "chat" or not lanes.is_lane_agent(agent) or not _switch_on():
        return lease
    try:
        db = service.db
        fast: dict = {}
        with db.tx() as c:
            hist, att = history(
                c, int(lease["task_id"]), int(lease["conversation_id"]), str(lease.get("prompt") or "")
            )
            conv = c.execute(
                "SELECT * FROM conversation WHERE conversation_id=?", (lease["conversation_id"],)
            ).fetchone()
            from agent_harbor.project_topics import workdir_for_conversation

            fast["project_topic"] = workdir_for_conversation(c, conv) is not None
        fast["history"] = hist
        if att is not None:
            fast["attachment"] = att
        st = _budget_state(db)
        if st is not None:
            fast["budget"] = st
        return lease | {"fast": fast}
    except Exception:  # noqa: BLE001 - the CLI path still answers
        log.exception("fast lease fields for task %s", lease.get("task_id"))
        return lease


# ---- ledger endpoint --------------------------------------------------------------------------------


class CallIn(BaseModel):
    """One API call of the fast path (llm_call columns the worker knows; cost is the ledger's)."""

    ts: str = Field(max_length=40)
    model: str | None = Field(default=None, max_length=80)
    input_tokens: int | None = Field(default=None, ge=0, le=10**8)
    output_tokens: int | None = Field(default=None, ge=0, le=10**8)
    cache_read_tokens: int | None = Field(default=None, ge=0, le=10**8)
    cache_write_5m_tokens: int | None = Field(default=None, ge=0, le=10**8)
    cache_write_1h_tokens: int | None = Field(default=None, ge=0, le=10**8)
    web_searches: int | None = Field(default=None, ge=0, le=1000)
    latency_ms: int | None = Field(default=None, ge=0, le=10**8)
    ttft_ms: int | None = Field(default=None, ge=0, le=10**8)
    status: str = Field(default="ok", pattern=r"^(ok|error|refusal|capped)$")
    stop_reason: str | None = Field(default=None, max_length=40)
    message_preview: str | None = Field(default=None, max_length=60)


class CallsIn(BaseModel):
    fencing_token: int
    calls: list[CallIn] = Field(min_length=1, max_length=20)


def register(app: FastAPI, service) -> None:
    db = service.db

    @app.post("/v1/executions/{execution_id}/llm_calls")
    async def llm_calls(execution_id: int, body: CallsIn, request: Request) -> dict:
        agent = getattr(request.state, "agent", None)  # set by the bearer-token middleware
        if agent is None:
            raise HTTPException(status_code=401, detail="unauthorized")
        with db.tx() as c:
            e = c.execute(
                "SELECT e.agent_id, e.task_id, e.fencing_token, e.status, t.conversation_id"
                " FROM execution e JOIN task t ON t.task_id=e.task_id WHERE e.execution_id=?",
                (execution_id,),
            ).fetchone()
        # a late report from a lost lease is still real money: record it when the execution is ours
        if e is None or e["agent_id"] != agent or e["fencing_token"] != body.fencing_token:
            raise HTTPException(status_code=409, detail="not this worker's execution")
        n = 0
        try:
            for call in body.calls:
                row = call.model_dump()
                row.update(
                    path="fast",
                    cost_kind="real",
                    agent=agent,
                    task_id=e["task_id"],
                    execution_id=execution_id,
                    conversation_id=e["conversation_id"],
                )
                _record(db, row)
                n += 1
        except Exception as ex:  # noqa: BLE001 - ImportError (no WP7) or a ledger failure
            log.error(
                "fast-path ledger row not recorded (%s); the lane stops the fast path", type(ex).__name__
            )
            raise HTTPException(status_code=503, detail="ledger unavailable") from None
        return {"ok": True, "recorded": n}
