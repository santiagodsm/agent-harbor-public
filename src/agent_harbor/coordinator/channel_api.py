"""Localhost API of the project channel (task 0064; desk in coordinator/channel.py, OPERATIONS 33).

    POST /channel/v1/post            {project, title?, text?, filename?, content_b64?}
    POST /channel/v1/ask             {project, question, options[], free_text, timeout_min, title?}
    GET  /channel/v1/ask/{ask_id}    ?project=<slug>&wait_s=<0..25>  (long poll while pending)

Outside /v1, so the worker bearer middleware does not apply. Every request must come from loopback
(the general allowlist also admits the LAN and the tailnet; this API does not) and carry the
channel's token in X-Harbor-Channel-Token. The token decides the channel; `project` must name that
same channel (a token for one project cannot reach another project's topic).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import logging
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from agent_harbor.audit_sampler import AuditSampler
from agent_harbor.coordinator.channel import (
    MAX_FILE_BYTES,
    MAX_TEXT,
    TOKEN_HEADER,
    ChannelError,
)

log = logging.getLogger("agent_harbor.channel.api")

PREFIX = "/channel/v1"
MAX_WAIT_S = 25
_SLUG = r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$"


class PostIn(BaseModel):
    project: str = Field(pattern=_SLUG)
    title: str | None = Field(default=None, max_length=300)
    text: str | None = Field(default=None, max_length=MAX_TEXT)
    filename: str | None = Field(default=None, max_length=300)
    content_b64: str | None = Field(default=None, max_length=(MAX_FILE_BYTES * 4) // 3 + 8)


class AskReqIn(BaseModel):
    project: str = Field(pattern=_SLUG)
    question: str = Field(max_length=1000)
    options: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=10)
    free_text: bool = True
    timeout_min: int = Field(default=60, ge=1, le=3 * 24 * 60)
    title: str | None = Field(default=None, max_length=300)


def _loopback(host: str | None) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def register(app: FastAPI, service, sampler: AuditSampler | None = None) -> None:
    db = service.db
    desk = service.channel
    sampler = sampler or AuditSampler()

    def channel_for(request: Request, project: str):
        client = request.client.host if request.client else None
        if not _loopback(client):
            db.audit(f"api:{client}", "channel.call", "rejected", metadata={"reason": "not loopback"})
            raise HTTPException(status_code=403, detail="the project channel answers only on localhost")
        ch = desk.by_token(request.headers.get(TOKEN_HEADER))
        if ch is None:
            admitted, suppressed = sampler.admit(f"channel:{client}")
            if admitted:  # bounded like other bad-token floods
                meta: dict = {"reason": "missing or invalid channel token"}
                if suppressed:
                    meta["suppressed"] = suppressed
                db.audit(f"api:{client}", "channel.call", "rejected", metadata=meta)
            raise HTTPException(status_code=401, detail="channel token required")
        if ch["slug"] != project:
            db.audit(
                f"channel:{ch['slug']}",
                "channel.call",
                "rejected",
                metadata={"reason": "token is for another project", "asked": project[:40]},
            )
            raise HTTPException(status_code=403, detail="this token is not for that project")
        return ch

    def fail(e: ChannelError):
        raise HTTPException(status_code=e.status, detail=e.detail) from None

    @app.post(f"{PREFIX}/post")
    async def channel_post(body: PostIn, request: Request) -> dict:
        ch = channel_for(request, body.project)
        data = None
        if body.content_b64 is not None:
            try:
                data = base64.b64decode(body.content_b64, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(status_code=422, detail="content_b64 is not valid base64") from None
        try:
            return await desk.post(ch, body.title, body.text, body.filename, data)
        except ChannelError as e:
            fail(e)

    @app.post(f"{PREFIX}/ask")
    async def channel_ask(body: AskReqIn, request: Request) -> dict:
        ch = channel_for(request, body.project)
        try:
            return await desk.ask(
                ch, body.question, body.options, body.free_text, body.timeout_min, body.title
            )
        except ChannelError as e:
            fail(e)

    @app.get(PREFIX + "/ask/{ask_id}")
    async def channel_ask_status(
        ask_id: int,
        request: Request,
        project: Annotated[str, Query(pattern=_SLUG)],
        wait_s: Annotated[int, Query(ge=0, le=MAX_WAIT_S)] = 0,
    ) -> dict:
        ch = channel_for(request, project)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        while True:
            try:
                out = desk.ask_status(ch, ask_id)
            except ChannelError as e:
                fail(e)
            if out["status"] != "pending" or loop.time() >= deadline:
                return out
            await asyncio.sleep(min(1.0, max(0.05, deadline - loop.time())))
