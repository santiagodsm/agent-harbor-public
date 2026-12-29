"""Small blocking client of transcribe-svc's localhost API (W12, OPERATIONS 22), for the audio lane.

Runs on harbor-files' worker thread only (never an asyncio loop). Every call has a short hard
timeout; anything that means "the transcriber cannot take work now" (not running, not installed,
`ready: false` -> 503, queue full -> 429, token missing or not accepted) is `TranscriberUnavailable`
and the lane simply waits and retries later (W17 rule: queue and retry, never block). A 4xx about
the request itself (path refused, bad job id) is `TranscriberRefused` and fails that one job.

The token is read from `<home>/config/transcribe.token` (0600, created by transcribe-svc at its
first start) on every call, never cached or logged, and sent only to 127.0.0.1.
Results are NOT read through the API: the lane reads the output markers (`<stem>.done`,
`<stem>.error.json`) on the internal disk, which is what transcribe-svc defines as final.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_PORT = 8746  # transcribe.settings.DEFAULT_TRANSCRIBE_PORT (not imported: keeps this light)
TIMEOUT_S = 5.0


class TranscriberUnavailable(RuntimeError):
    """Not running, not ready, busy queue, or no usable token: wait and retry."""


class TranscriberRefused(ValueError):
    """The service refused this request (4xx other than 401/404/429)."""


def port_from_env(env=None) -> int:
    env = os.environ if env is None else env
    v = env.get("HARBOR_TRANSCRIBE_PORT", "")
    if v.isdigit() and 1024 < int(v) < 65536:
        return int(v)
    return DEFAULT_PORT


class TranscribeClient:
    def __init__(self, home: Path, port: int | None = None, timeout: float = TIMEOUT_S):
        self.token_path = Path(home) / "config" / "transcribe.token"
        self.base = f"http://127.0.0.1:{int(port or port_from_env())}"
        self.timeout = timeout

    def _token(self) -> str:
        try:
            tok = self.token_path.read_text().strip()
        except OSError as e:
            raise TranscriberUnavailable("transcriber token not found (service never started?)") from e
        if len(tok) < 32:
            raise TranscriberUnavailable("transcriber token unreadable")
        return tok

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token()}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 - fixed 127.0.0.1
                raw = r.read(1024 * 1024)
                status = r.status
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                raw = e.read(64 * 1024)
            except OSError:
                raw = b""
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise TranscriberUnavailable(f"transcriber not responding ({type(e).__name__})") from e
        try:
            out = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except ValueError:
            out = {}
        return status, out if isinstance(out, dict) else {}

    def submit(self, audio: Path, out_dir: Path, job_id: str, language: str | None = None) -> dict:
        body = {"audio": str(audio), "out_dir": str(out_dir), "job_id": job_id}
        if language:
            body["language"] = language
        status, out = self._call("POST", "/v1/jobs", body)
        if status in (200, 202):
            return out
        detail = str(out.get("detail") or f"HTTP {status}")[:300]
        if status in (401, 429) or status >= 500:
            raise TranscriberUnavailable(detail)  # 503 = not ready (no model yet), 429 = queue full
        raise TranscriberRefused(detail)

    def get(self, job_id: str) -> dict | None:
        """The job row, or None when transcribe-svc does not know the job (lost: resubmit)."""
        status, out = self._call("GET", f"/v1/jobs/{job_id}")
        if status == 200:
            return out
        if status == 404:
            return None
        raise TranscriberUnavailable(str(out.get("detail") or f"HTTP {status}")[:300])
