"""Localhost API of transcribe-svc (design notes section 2). Bound to 127.0.0.1 only.

  GET  /v1/health        no auth (selfheal's check_ and busy_)
  POST /v1/jobs          {audio, out_dir, language?, model?, job_id?} -> 202 {id, status, created}
  GET  /v1/jobs/{id}     the job row (status, reason, outputs)
  POST /v1/speak         {text, lang: es|en} -> audio/ogg (task 0137: `say` voice-note replies)

Every route except health needs `Authorization: Bearer <token>`. The token is a random value in
`<home>/config/transcribe.token` (0600, created at first start, readable only by miniowner); it
keeps other local users and browser pages out. Handlers are plain `def` (thread pool), and none of
them touches HomeData: submit checks paths lexically only, the worker does the rest.
"""

from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from agent_harbor.transcribe import speak as speak_mod
from agent_harbor.transcribe.service import SubmitError, TranscribeService


class JobIn(BaseModel):
    audio: str = Field(min_length=1, max_length=1000)
    out_dir: str = Field(min_length=1, max_length=1000)
    language: str | None = Field(default=None, max_length=3)
    model: str | None = Field(default=None, max_length=40)
    job_id: str | None = Field(default=None, max_length=80)


class SpeakIn(BaseModel):
    text: str = Field(min_length=1, max_length=speak_mod.TEXT_MAX)
    lang: str = Field(default="es", pattern=r"^(es|en)$")


def ensure_token(path: Path) -> str:
    """Read the token, creating it (0600) on first start. Never logged."""
    try:
        tok = path.read_text().strip()
        if len(tok) >= 32:
            return tok
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tok = secrets.token_urlsafe(32)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.replace(tmp, path)
    return tok


def read_token(path: Path) -> str | None:
    try:
        tok = path.read_text().strip()
    except OSError:
        return None
    return tok or None


def auth(request: Request) -> None:
    token: str = request.app.state.token
    h = request.headers.get("authorization", "")
    got = h[7:] if h.lower().startswith("bearer ") else ""
    if not got or not hmac.compare_digest(got.encode(), token.encode()):
        raise HTTPException(401, "unauthorized")


# module level, so the annotation resolves under `from __future__ import annotations`
Auth = Annotated[None, Depends(auth)]


def create_app(service: TranscribeService, token: str) -> FastAPI:
    if len(token) < 32:
        raise ValueError("transcribe token too short")
    app = FastAPI(title="transcribe-svc", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token = token

    @app.get("/v1/health")
    def health() -> dict:
        return service.health()

    @app.post("/v1/jobs", status_code=202)
    def submit(body: JobIn, _: Auth) -> dict:
        try:
            job, created = service.submit(body.audio, body.out_dir, body.language, body.model, body.job_id)
        except SubmitError as e:
            raise HTTPException(e.status, str(e)) from e
        return {"id": job["id"], "status": job["status"], "created": created}

    @app.get("/v1/jobs/{job_id}")
    def get_job(job_id: str, _: Auth) -> dict:
        job = service.store.get(job_id)
        if job is None:
            raise HTTPException(404, "not found")
        return job

    @app.post("/v1/speak")
    def speak(body: SpeakIn, _: Auth) -> Response:
        """Task 0137 (WP8): a short reply as an OGG/Opus voice note (`say` + ffmpeg, about 1 s)."""
        try:
            data = speak_mod.speak(service.cfg.home, body.text, body.lang)
        except speak_mod.VoiceError as e:
            raise HTTPException(503, str(e)) from e
        return Response(content=data, media_type="audio/ogg")

    return app
