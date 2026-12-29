"""Async client of the harbor-files localhost API (W10). Used by the gateway on the event loop.

Every call has a short hard timeout and turns "service down" into `FilesUnavailable`, so the bot
answers "the file service is not responding" instead of waiting: harbor-files may be stopped,
not installed yet (W11 installs it) or busy. Nothing here retries; the user (or the next events
tick) does. The token is the caller's identity on the API (secrets.env `HARBOR_FILES_TOKEN`); it
is sent only to 127.0.0.1 and never logged.
"""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger("agent_harbor.coordinator.files_client")

TIMEOUT_S = 5.0  # decisions may run the filing copy inline (bounded by harbor-files itself)
HEALTH_TIMEOUT_S = 2.0
DECISION_TIMEOUT_S = 30.0


class FilesUnavailable(RuntimeError):
    """Not reachable, timed out, 5xx, or no token configured."""


class FilesRefused(RuntimeError):
    """The service answered 4xx (bad input, wrong state, not found)."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class FilesClient:
    def __init__(self, base_url: str, token: str | None, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url
        self.token = token
        self._transport = transport  # tests: httpx.ASGITransport over the real harbor-files app

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def _client(self, timeout: float) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        return httpx.AsyncClient(
            base_url=self.base_url, headers=headers, timeout=timeout, transport=self._transport
        )

    async def health(self) -> dict | None:
        """The health JSON, or None when the service does not answer within 2 s. No token needed."""
        try:
            async with self._client(HEALTH_TIMEOUT_S) as c:
                r = await c.get("/v1/health")
            if r.status_code == 200:
                data = r.json()
                return data if isinstance(data, dict) and data.get("ok") else None
        except (httpx.HTTPError, ValueError) as e:
            log.info("harbor-files health: %s", type(e).__name__)
        return None

    async def _call(self, method: str, path: str, timeout: float = TIMEOUT_S, **kw) -> dict:
        if not self.token:
            raise FilesUnavailable("the file service is not set up for this bot yet (no caller token)")
        try:
            async with self._client(timeout) as c:
                r = await c.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise FilesUnavailable(f"the file service is not responding ({type(e).__name__})") from e
        if r.status_code >= 500 or r.status_code in (401, 501):
            # 401: our token is not (or no longer) registered; 503: drive not responding
            detail = _detail(r)
            raise FilesUnavailable(detail or f"the file service answered {r.status_code}")
        if r.status_code >= 400:
            raise FilesRefused(r.status_code, _detail(r) or f"refused ({r.status_code})")
        try:
            data = r.json()
        except ValueError as e:
            raise FilesUnavailable("the file service sent an unreadable answer") from e
        return data if isinstance(data, dict) else {}

    async def get(self, file_id: int) -> dict:
        return await self._call("GET", f"/v1/files/{int(file_id)}")

    async def find(self, q: str, limit: int = 5, **filters) -> list[dict]:
        params = {"q": q, "limit": limit, **{k: v for k, v in filters.items() if v}}
        return (await self._call("GET", "/v1/find", params=params)).get("results") or []

    async def recent(self, state: str = "filed", limit: int = 10) -> dict:
        return await self._call("GET", "/v1/recent", params={"state": state, "limit": limit})

    async def categories(self) -> list[dict]:
        return (await self._call("GET", "/v1/categories")).get("categories") or []

    async def approve_category(self, path: str) -> dict:
        return await self._call("POST", "/v1/categories", json={"path": path})

    async def decide(self, file_id: int, action: str, **fields) -> dict:
        body = {"action": action, **{k: v for k, v in fields.items() if v is not None}}
        return await self._call(
            "POST", f"/v1/files/{int(file_id)}/decision", timeout=DECISION_TIMEOUT_S, json=body
        )

    async def link_matter(self, file_id: int, matter_id: int) -> dict:
        """W21: tag the catalog file `matter:<id>` (harbor-files POST /v1/files/<id>/link)."""
        return await self._call("POST", f"/v1/files/{int(file_id)}/link", json={"matter": int(matter_id)})

    async def reprocess(self, file_id: int) -> dict:
        """W18: queue a reprocess (202 + {queued, request_id, mode})."""
        return await self._call("POST", f"/v1/files/{int(file_id)}/reprocess")

    async def digest(self, since: str | None = None) -> dict:
        """W18: the filing part of the daily digest (auto-filed, held, waiting > 3 days)."""
        return await self._call("GET", "/v1/digest", params={"since": since} if since else None)

    async def audio_choice(self, file_id: int, choice: str) -> dict:
        """W17: [Transcribe] / [Catalog only] for an audio file ("song or speech?")."""
        return await self._call("POST", f"/v1/files/{int(file_id)}/audio", json={"choice": choice})

    async def export(self, file_id: int) -> dict:
        return await self._call("POST", f"/v1/files/{int(file_id)}/export", timeout=DECISION_TIMEOUT_S)


def _detail(r: httpx.Response) -> str:
    try:
        d = r.json().get("detail")
    except (ValueError, AttributeError):
        return ""
    return str(d)[:200] if d else ""
