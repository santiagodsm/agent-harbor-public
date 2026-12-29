"""Localhost API of harbor-files (FP section 3.2). Bound to 127.0.0.1 only.

Every /v1 route except /v1/health needs `Authorization: Bearer <caller token>`; the token is the
caller's identity (names in bodies are never trusted). Every read and decision is filtered by the
caller's scopes; a file in another scope answers 404, exactly like a missing one. Decisions and
category approval are for caller `pilot` only (DECIDING_CALLERS); others get 403.

Handlers are plain `def` (FastAPI runs them in its thread pool), so nothing here runs on the
asyncio loop. /v1/ingest does not touch HomeData: it validates and drops a hand-off in the
caller's spool; the service loop lands it (same idempotent path as a spool file).
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from agent_harbor.files import autofile, callers, catalog, categories, exit, export, reprocess, spool
from agent_harbor.files.callers import Caller, TokenRegistry
from agent_harbor.files.service import FilesService

log = logging.getLogger("agent_harbor.files.api")


class SourceIn(BaseModel):
    channel: str | None = Field(default=None, max_length=100)
    bot: str | None = Field(default=None, max_length=100)
    chat_id: str | None = Field(default=None, max_length=100)
    topic_id: str | None = Field(default=None, max_length=100)
    message_id: str | None = Field(default=None, max_length=100)
    sender_id: str | None = Field(default=None, max_length=100)
    caption: str | None = Field(default=None, max_length=2000)
    received_at: str | None = Field(default=None, max_length=40)
    original_name: str | None = Field(default=None, max_length=255)


class IngestIn(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,80}$")
    scope: str | None = Field(default=None, max_length=80)
    intent: Literal["archive", "instruction"] = "archive"
    file: str = Field(min_length=1, max_length=1000)
    source: SourceIn = Field(default_factory=SourceIn)


class CategoryIn(BaseModel):
    path: str = Field(pattern=r"^[a-z][a-z-]{1,30}$")
    label_es: str | None = Field(default=None, max_length=40)


class LinkIn(BaseModel):
    matter: int = Field(gt=0, lt=10**9)


class AudioChoiceIn(BaseModel):
    choice: Literal["transcribe", "catalog"]  # W17: the answer to "song or speech?"


class DecisionIn(BaseModel):
    action: Literal["accept", "change", "reject", "later"]
    category: str | None = Field(default=None, max_length=40)
    subject: str | None = Field(default=None, max_length=60)
    title: str | None = Field(default=None, max_length=200)
    doc_date: str | None = Field(default=None, max_length=10)
    tags: list[Annotated[str, Field(max_length=40)]] | None = Field(default=None, max_length=20)


def caller_dep(request: Request) -> Caller:
    """The bearer token is the caller's identity; anything else is 401."""
    auth = request.headers.get("authorization", "")
    tok = auth[7:] if auth.lower().startswith("bearer ") else None
    caller = request.app.state.tokens.identify(tok)
    if caller is None:
        raise HTTPException(401, "unauthorized")
    return caller


# module level, so the annotation resolves under `from __future__ import annotations`
CallerDep = Annotated[Caller, Depends(caller_dep)]

# Review fix wave A (finding 2): only the coordinator (caller `pilot`, relaying the owner's taps)
# may decide where a file goes or create/approve a category. Other callers (`agents`: Shelly's
# sessions through the files tool) keep the reads (find, get, recent, categories list), export
# and reprocess. Fail closed: any caller that is not named here is refused on these routes.
DECIDING_CALLERS = frozenset({"pilot"})


def decider_dep(caller: CallerDep) -> Caller:
    if caller.name not in DECIDING_CALLERS:
        raise HTTPException(403, "only the owner's bot may decide files or approve categories")
    return caller


DeciderDep = Annotated[Caller, Depends(decider_dep)]


def create_app(service: FilesService, tokens: TokenRegistry) -> FastAPI:
    p = service.p
    app = FastAPI(title="harbor-files", docs_url=None, redoc_url=None, openapi_url=None)

    app.state.tokens = tokens

    @app.get("/v1/health")
    def health() -> dict:
        return service.health()

    @app.post("/v1/ingest", status_code=202)
    def ingest(body: IngestIn, caller: CallerDep) -> dict:
        scope = body.scope or caller.default_scope
        try:
            callers.check_scope(caller, scope)
            data = {
                "v": spool.VERSION,
                "caller": caller.name,
                "scope": scope,
                **body.model_dump(exclude={"scope"}),
            }
            data["source"] = {k: v for k, v in body.source.model_dump().items() if v is not None}
            # validate the payload path now so the caller gets the error, not a bad/ file later
            spool.parse(data, caller.name, p.cfg.spool_in, p.cfg.tmp_dir)
            spool.write_handoff(p.cfg.spool_in, data)
        except callers.CallerError as e:
            raise HTTPException(403, str(e)) from e
        except spool.BadHandoff as e:
            raise HTTPException(422, str(e)) from e
        return {"accepted": True, "id": body.id, "scope": scope}

    @app.get("/v1/files/{file_id}")
    def get_file(file_id: int, caller: CallerDep) -> dict:
        out = catalog.get(p.db, file_id, caller.allowed_scopes)
        if out is None:
            raise HTTPException(404, "not found")
        return out

    @app.get("/v1/find")
    def find(
        caller: CallerDep,
        q: Annotated[str, Query(max_length=200)],
        scope: Annotated[str | None, Query(max_length=80)] = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
        # W10 filters (/find in:finance type:pdf 2025); shapes fixed here, values bound in SQL
        category: Annotated[str | None, Query(pattern=r"^[a-z][a-z-]{1,30}$")] = None,
        kind: Annotated[str | None, Query(pattern=r"^[a-z0-9]{1,10}$")] = None,
        year: Annotated[str | None, Query(pattern=r"^[0-9]{4}$")] = None,
    ) -> dict:
        if scope is not None:
            try:
                callers.check_scope(caller, scope)
            except callers.CallerError as e:
                raise HTTPException(403, str(e)) from e
        return {
            "results": catalog.find(
                p.db,
                q,
                caller.allowed_scopes,
                scope=scope,
                limit=limit,
                category=category,
                kind=kind,
                year=year,
            )
        }

    @app.get("/v1/recent")
    def recent(
        caller: CallerDep,
        state: Literal["filed", "pending"] = "filed",
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
    ) -> dict:
        """W10 /files and /inbox, and the catalog tool's files_recent."""
        return catalog.recent(p.db, caller.allowed_scopes, state=state, limit=limit)

    @app.get("/v1/categories")
    def list_categories(caller: CallerDep) -> dict:
        return {"categories": catalog.categories(p.db)}

    @app.post("/v1/categories")
    def approve_category(body: CategoryIn, caller: DeciderDep) -> dict:
        """W10 [Approve] of a new top-level category: the caller relays the owner's tap."""
        try:
            return categories.approve(p.db, caller, body.path, body.label_es)
        except categories.CategoryError as e:
            raise HTTPException(422, str(e)) from e

    @app.post("/v1/files/{file_id}/export")
    def export_file(file_id: int, caller: CallerDep) -> dict:
        """W10 [Send]: copy the filed file to the caller's own spool (internal disk)."""
        try:
            return export.export(p, caller, file_id)
        except export.ExportError as e:
            raise HTTPException(e.status, str(e)) from e

    @app.post("/v1/files/{file_id}/decision")
    def decision(file_id: int, body: DecisionIn, caller: DeciderDep) -> dict:
        fields = body.model_dump(exclude={"action"}, exclude_none=True)
        try:
            return exit.decide(p, caller, file_id, body.action, fields)
        except exit.NotFound as e:
            raise HTTPException(404, "not found") from e
        except exit.DecisionError as e:
            raise HTTPException(e.status, str(e)) from e

    @app.post("/v1/files/{file_id}/audio")
    def audio_choice(file_id: int, body: AudioChoiceIn, caller: DeciderDep) -> dict:
        """W17 [Transcribe] / [Catalog only] for an audio file the lane could not place. Integration
        (wave B): a decision, so `pilot` only (wave A finding 2)."""
        try:
            return service.audio.answer(caller, file_id, body.choice)
        except exit.NotFound as e:
            raise HTTPException(404, "not found") from e
        except exit.DecisionError as e:
            raise HTTPException(e.status, str(e)) from e

    @app.post("/v1/files/{file_id}/link")
    def link(file_id: int, body: LinkIn, caller: DeciderDep) -> dict:
        """W21: the caller tied this file to one of its matters; tag it `matter:<id>`. Integration
        (wave B): `pilot` only, like the other writes (wave A finding 2); only the bot links."""
        out = catalog.link_matter(p.db, file_id, body.matter, caller.allowed_scopes)
        if out is None:
            raise HTTPException(404, "not found")
        return out

    @app.post("/v1/files/{file_id}/reprocess", status_code=202)
    def reprocess_file(file_id: int, caller: CallerDep) -> dict:
        """W18: queue a reprocess (the service loop runs it); see files/reprocess.py."""
        try:
            return reprocess.request(p, caller, file_id)
        except reprocess.ReprocessError as e:
            raise HTTPException(e.status, str(e)) from e

    @app.get("/v1/digest")
    def digest(
        caller: CallerDep,
        since: Annotated[str | None, Query(max_length=40, pattern=r"^[0-9T:.+Z-]{10,40}$")] = None,
    ) -> dict:
        """W18: the filing part of the daily digest (auto-filed, held, waiting > 3 days), for the
        caller's scopes only. Read-only and fast (catalog only, no HomeData)."""
        return autofile.digest(p, caller.allowed_scopes, since)

    return app
