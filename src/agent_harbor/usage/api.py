"""Worker-facing usage endpoints on the coordinator's worker API (task 0136, WP7).

Behind the API's middleware (source allowlist + worker bearer token); the agent recorded is the
authenticated identity, never a body field.

- POST /v1/usage/calls   one fast-path API call -> one `llm_call` row (real cost, computed here from
                         the usage if the worker sends no cost). Only path 'fast' (and 'handoff')
                         with cost_kind 'real': notional rows come from completions only.
- POST /v1/usage/budget  the budget guard's status (read-only; POST because the worker client
                         only posts). WP6's chat lane wraps it in `budget.BudgetGuard` (60 s cache).
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_harbor.usage import budget, ledger

log = logging.getLogger("agent_harbor.usage.api")


class UsageCallIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: Literal["fast", "handoff"] = "fast"
    model: str | None = Field(default=None, max_length=100)
    cost_kind: Literal["real"] = "real"
    input_tokens: int | None = Field(default=None, ge=0, le=100_000_000)
    output_tokens: int | None = Field(default=None, ge=0, le=100_000_000)
    cache_read_tokens: int | None = Field(default=None, ge=0, le=100_000_000)
    cache_write_5m_tokens: int | None = Field(default=None, ge=0, le=100_000_000)
    cache_write_1h_tokens: int | None = Field(default=None, ge=0, le=100_000_000)
    web_searches: int | None = Field(default=None, ge=0, le=10_000)
    cost_usd: float | None = Field(default=None, ge=0, le=1_000)
    task_id: int | None = None
    execution_id: int | None = None
    conversation_id: int | None = None
    latency_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    ttft_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    status: Literal["ok", "error", "refusal", "capped"] = "ok"
    stop_reason: str | None = Field(default=None, max_length=50)
    message_preview: str | None = Field(default=None, max_length=400)
    ts: str | None = Field(default=None, pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
    agent: str | None = None  # ignored: the authenticated identity is recorded


def register(app: FastAPI, service, worker_identity) -> None:
    db = service.db

    @app.post("/v1/usage/calls")
    async def usage_call(body: UsageCallIn, request: Request, agent: str = Depends(worker_identity)) -> dict:
        d = body.model_dump()
        d.pop("agent", None)
        u = ledger.Usage(
            **{
                k: d.pop(k)
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_write_5m_tokens",
                    "cache_write_1h_tokens",
                    "web_searches",
                )
            }  # fmt: skip
        )
        try:
            row = ledger.build_row(usage=u, agent=agent, **d)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from None
        rid = ledger.insert_row(db, row)
        return {"ok": True, "id": rid, "cost_usd": row["cost_usd"]}

    @app.post("/v1/usage/budget")
    async def usage_budget(agent: str = Depends(worker_identity)) -> dict:
        try:
            st = budget.status(db)
        except Exception:  # noqa: BLE001 - the client fails closed on a non-200
            log.exception("budget status failed")
            raise HTTPException(status_code=503, detail="budget unavailable") from None
        return {"ok": True, "budget": st.to_dict()}
