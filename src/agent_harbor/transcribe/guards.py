"""Before each job: wait until the mini can afford a transcription (design notes section 2).

Conditions (all must hold; re-checked every `guard_poll_s`, given up after `guard_max_wait_s`):
  - memory pressure normal (kern.memorystatus_vm_pressure_level == 1), swap under 2 GB,
    internal disk free over `disk_min_free_gb` (same probe as harbor-files, files.resources);
  - MediaApp is not transcribing: GET http://127.0.0.1:8787/api/status, busy when
    `current_job` or `queue_depth` is set (the same test selfheal's busy_mediaapp uses);
  - Ollama has no large model loaded: GET http://127.0.0.1:11434/api/ps, busy when any loaded
    model is at least `ollama_large_mb`.

Neighbour rules (hard): only those two GETs, read-only, with a timeout. Nothing here ever stops,
unloads, posts to or otherwise calls into MediaApp or Ollama. A neighbour that is not running
(connection refused) cannot compete, so it counts as free; one that does not answer in time or
answers garbage counts as unknown, and unknown means wait (fail closed).
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from agent_harbor.files.resources import Reading, system_probe
from agent_harbor.transcribe.settings import MEDIAAPP_STATUS_URL, OLLAMA_PS_URL, TranscribeConfig

log = logging.getLogger("agent_harbor.transcribe.guards")

FREE, BUSY, UNKNOWN = "free", "busy", "unknown"


class GuardTimeout(RuntimeError):
    """The guards stayed closed for longer than guard_max_wait_s."""


@dataclass(frozen=True)
class Neighbour:
    state: str  # free | busy | unknown
    detail: str


def http_get_json(url: str, timeout: float) -> object:
    """Read-only GET of a fixed localhost status URL. Raises ConnectionRefusedError when nothing
    listens, other OSError/ValueError on timeouts and bad answers."""
    if url not in (MEDIAAPP_STATUS_URL, OLLAMA_PS_URL):  # belt and braces: no other neighbour call
        raise ValueError(f"refusing to call {url}")
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed localhost URL
            return json.loads(r.read(1024 * 1024).decode("utf-8"))
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            raise e.reason from e
        raise


def _read(url: str, timeout: float, fetch: Callable[[str, float], object]) -> tuple[str, object]:
    try:
        return "ok", fetch(url, timeout)
    except ConnectionRefusedError:
        return "down", None
    except Exception as e:  # noqa: BLE001 - timeouts, HTTP errors, bad JSON: all "unknown"
        return "error", f"{type(e).__name__}: {str(e)[:120]}"


def mediaapp_state(timeout: float, fetch: Callable[[str, float], object] = http_get_json) -> Neighbour:
    how, data = _read(MEDIAAPP_STATUS_URL, timeout, fetch)
    if how == "down":
        return Neighbour(FREE, "MediaApp not running")
    if how == "error" or not isinstance(data, dict):
        return Neighbour(
            UNKNOWN, f"MediaApp status unreadable ({data if how == 'error' else 'not an object'})"
        )
    if data.get("current_job") or data.get("queue_depth"):
        return Neighbour(BUSY, f"MediaApp is transcribing (queue {data.get('queue_depth') or 0})")
    return Neighbour(FREE, "MediaApp idle")


def ollama_state(
    timeout: float, large_mb: float, fetch: Callable[[str, float], object] = http_get_json
) -> Neighbour:
    how, data = _read(OLLAMA_PS_URL, timeout, fetch)
    if how == "down":
        return Neighbour(FREE, "Ollama not running")
    if how == "error" or not isinstance(data, dict) or not isinstance(data.get("models", []), list):
        return Neighbour(UNKNOWN, f"Ollama status unreadable ({data if how == 'error' else 'bad shape'})")
    for m in data.get("models") or []:
        if not isinstance(m, dict):
            continue
        size = m.get("size_vram") or m.get("size") or 0
        try:
            mb = float(size) / 1024**2
        except (TypeError, ValueError):
            return Neighbour(UNKNOWN, "Ollama model size unreadable")
        if mb >= large_mb:
            return Neighbour(BUSY, f"Ollama has a large model loaded ({m.get('name', '?')}, {mb:.0f} MB)")
    return Neighbour(FREE, "Ollama has no large model loaded")


class Guards:
    def __init__(
        self,
        cfg: TranscribeConfig,
        *,
        probe: Callable[[], Reading] | None = None,
        fetch: Callable[[str, float], object] = http_get_json,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self.probe = probe or (lambda: system_probe(cfg.home))
        self.fetch = fetch
        self.sleep = sleep
        self.clock = clock
        self.last: dict = {"ok": None, "why": "not checked yet", "at": None}

    def check(self) -> tuple[bool, str]:
        """One pass over every condition; the first closed one is the reason."""
        r = self.probe()
        if r.pressure_level is None or r.swap_used_mb is None or r.disk_free_gb is None:
            return self._note(False, "resource probe failed")
        if r.pressure_level != 1:
            return self._note(False, f"memory pressure level {r.pressure_level}")
        if r.swap_used_mb >= self.cfg.swap_max_mb:
            return self._note(False, f"swap {r.swap_used_mb:.0f} MB")
        if r.disk_free_gb <= self.cfg.disk_min_free_gb:
            return self._note(False, f"internal disk free {r.disk_free_gb:.1f} GB")
        pw = mediaapp_state(self.cfg.neighbour_timeout_s, self.fetch)
        if pw.state != FREE:
            return self._note(False, pw.detail)
        ol = ollama_state(self.cfg.neighbour_timeout_s, self.cfg.ollama_large_mb, self.fetch)
        if ol.state != FREE:
            return self._note(False, ol.detail)
        return self._note(True, "ok")

    def _note(self, ok: bool, why: str) -> tuple[bool, str]:
        self.last = {"ok": ok, "why": why, "at": round(time.time())}
        return ok, why

    def wait(
        self, on_wait: Callable[[str], None] | None = None, stop: Callable[[], bool] | None = None
    ) -> None:
        """Block until every guard is open; GuardTimeout after guard_max_wait_s."""
        deadline = self.clock() + self.cfg.guard_max_wait_s
        logged = None
        while True:
            ok, why = self.check()
            if ok:
                return
            if why != logged:
                log.info("waiting before the next job: %s", why)
                logged = why
            if on_wait:
                on_wait(why)
            if stop and stop():
                raise GuardTimeout(f"service stopping while waiting ({why})")
            left = deadline - self.clock()
            if left <= 0:
                raise GuardTimeout(f"waited {self.cfg.guard_max_wait_s:.0f} s; last reason: {why}")
            self.sleep(min(self.cfg.guard_poll_s, left))
