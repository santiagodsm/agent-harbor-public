"""Whisper kept loaded during active hours, under memory guards (task 0137, WP8; design 6.2).

Rule (switch `whisper_active_hours`, on unless set to false in awareness.json):
- 07:00-23:00 local time: the MLX child stays loaded up to ACTIVE_IDLE_S (4 h) after its last job,
  so the next voice note skips the model load. Outside those hours, or with the switch off: the old
  `idle_unload_s` (10 min).
- While the child is loaded and idle, a guard runs every CHECK_EVERY_S (60 s) and unloads it AT
  ONCE when any of these holds (the mini is a 16 GB machine shared with MediaApp, which leaks
  memory, and Ollama):
    memory pressure not normal; free memory under FREE_MIN_MB (5 GB); swap in use over
    WARM_SWAP_MAX_MB (Whisper must never be what pushes the mini into swap); Ollama has ANY model
    loaded; MediaApp is transcribing; any reading unknown (fail closed: unloading is cheap, the
    next voice note loads it again).
  These are read-only probes: two sysctl reads and the two fixed localhost GETs of guards.py.
  Nothing here ever calls into MediaApp or Ollama beyond those GETs.
- The child's resident memory (RSS, `ps`) is measured after every job and logged; the first
  measurement ever is also kept in `data/transcribe-warm.json` (design 10.1 open item: "Whisper
  warm RSS").
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from agent_harbor.transcribe.guards import FREE, mediaapp_state, ollama_state

log = logging.getLogger("agent_harbor.transcribe.warm")

SWITCH = "whisper_active_hours"
ACTIVE_START_H = 7
ACTIVE_END_H = 23  # exclusive: 22:59 is active, 23:00 is not
ACTIVE_IDLE_S = 4 * 3600.0
CHECK_EVERY_S = 60.0
FREE_MIN_MB = 5 * 1024.0
WARM_SWAP_MAX_MB = 512.0
SYSCTL = "/usr/sbin/sysctl"
PS = "/bin/ps"
STATE_FILE = "transcribe-warm.json"


def read_memory() -> dict:
    """{'pressure': int|None, 'free_mb': float|None, 'swap_mb': float|None}. Free memory is the
    kernel's "memory free percentage" (kern.memorystatus_level, what `memory_pressure` prints)
    times the RAM size. Never raises."""
    out: dict = {"pressure": None, "free_mb": None, "swap_mb": None}
    try:
        lines = subprocess.run(
            [
                SYSCTL,
                "-n",
                "kern.memorystatus_vm_pressure_level",
                "kern.memorystatus_level",
                "hw.memsize",
                "vm.swapusage",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.splitlines()
    except (OSError, subprocess.TimeoutExpired):
        return out
    try:
        out["pressure"] = int(lines[0].strip())
        out["free_mb"] = float(lines[1].strip()) / 100.0 * int(lines[2].strip()) / 1024**2
    except (IndexError, ValueError):
        pass
    if len(lines) > 3:
        from agent_harbor.files.resources import _parse_swap_used

        out["swap_mb"] = _parse_swap_used(lines[3])
    return out


def child_rss_mb(pid: int | None) -> int | None:
    if not pid:
        return None
    try:
        r = subprocess.run(
            [PS, "-o", "rss=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5, check=False
        )
        kb = int((r.stdout or "").strip() or 0)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return round(kb / 1024) if kb > 0 else None


def _switch_on() -> bool:
    try:
        from agent_harbor.awareness import switches

        return switches.enabled(SWITCH)
    except Exception:  # noqa: BLE001
        return True


class WarmKeeper:
    def __init__(
        self,
        cfg,
        *,
        memory: Callable[[], dict] = read_memory,
        fetch=None,
        rss: Callable[[int | None], int | None] = child_rss_mb,
        clock: Callable[[], float] = time.monotonic,
        local_now: Callable[[], datetime] = datetime.now,
        switch_on: Callable[[], bool] = _switch_on,
    ):
        self.cfg = cfg
        self.memory = memory
        self.fetch = fetch
        self.rss = rss
        self.clock = clock
        self.local_now = local_now
        self.switch_on = switch_on
        self._next_check = 0.0
        self.last: dict = {"why": "not checked yet", "at": None}
        self.last_rss_mb: int | None = None
        self.first_rss_mb: int | None = self._load_first()

    # ---- rule ------------------------------------------------------------------------------------

    def active_now(self) -> bool:
        return self.switch_on() and ACTIVE_START_H <= self.local_now().hour < ACTIVE_END_H

    def idle_limit(self) -> float:
        return max(self.cfg.idle_unload_s, ACTIVE_IDLE_S) if self.active_now() else self.cfg.idle_unload_s

    def unload_reason(self) -> str | None:
        """The first guard that says "unload now", or None (keeping it is fine)."""
        m = self.memory()
        if m.get("pressure") is None or m.get("free_mb") is None or m.get("swap_mb") is None:
            return "memory probe failed"
        if m["pressure"] != 1:
            return f"memory pressure level {m['pressure']}"
        if m["free_mb"] < FREE_MIN_MB:
            return f"free memory {m['free_mb']:.0f} MB"
        if m["swap_mb"] > WARM_SWAP_MAX_MB:
            return f"swap {m['swap_mb']:.0f} MB"
        kw = {} if self.fetch is None else {"fetch": self.fetch}
        t = self.cfg.neighbour_timeout_s
        ol = ollama_state(t, 0.0, **kw)  # 0 MB: ANY loaded model counts
        if ol.state != FREE:
            return ol.detail if ol.detail.startswith("Ollama status") else "Ollama has a model loaded"
        pw = mediaapp_state(t, **kw)
        if pw.state != FREE:
            return pw.detail
        return None

    def tick(self, engine) -> str | None:
        """Between jobs (service tick). Stops the child when idle too long or when a guard says so.
        Returns the reason it was stopped, else None."""
        if not engine.loaded:
            self._next_check = 0.0
            return None
        now = self.clock()
        idle = now - engine.last_used
        limit = self.idle_limit()
        if idle >= limit:
            why = f"idle {idle:.0f} s (limit {limit:.0f} s)"
        else:
            if now < self._next_check:
                return None
            self._next_check = now + CHECK_EVERY_S
            why = self.unload_reason()
            self.last = {"why": why or "ok", "at": round(time.time())}
            if why is None:
                return None
        log.info("unloading the Whisper model: %s", why)
        engine.stop()
        self.last = {"why": f"unloaded: {why}", "at": round(time.time())}
        return why

    # ---- RSS -------------------------------------------------------------------------------------

    def _state_path(self) -> Path:
        return Path(self.cfg.data_dir) / STATE_FILE

    def _load_first(self) -> int | None:
        try:
            v = json.loads(self._state_path().read_text()).get("first_rss_mb")
            return int(v) if v else None
        except (OSError, ValueError, AttributeError, TypeError):
            return None

    def after_job(self, engine, peak_mb: int | None = None) -> int | None:
        """Measure the warm child's RSS after a job; log it; keep the first one on disk."""
        mb = self.rss(engine.pid)
        if mb is None:
            return None
        self.last_rss_mb = mb
        first = self.first_rss_mb is None
        log.info(
            "Whisper child RSS %d MB after a job (MLX peak %s MB)%s",
            mb,
            peak_mb if peak_mb is not None else "?",
            " - first measurement" if first else "",
        )
        if first:
            self.first_rss_mb = mb
            p = self._state_path()
            try:
                p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                tmp = p.with_name(p.name + ".tmp")
                tmp.write_text(
                    json.dumps(
                        {
                            "first_rss_mb": mb,
                            "peak_mb": peak_mb,
                            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        }
                    )
                    + "\n"
                )
                os.chmod(tmp, 0o600)
                tmp.replace(p)
            except OSError as e:
                log.warning("could not record the first Whisper RSS: %s", e)
        return mb

    def status(self, engine=None) -> dict:
        return {
            "switch": self.switch_on(),
            "rule": f"{ACTIVE_START_H:02d}:00-{ACTIVE_END_H:02d}:00 keep {ACTIVE_IDLE_S / 3600:g} h idle;"
            f" else {self.cfg.idle_unload_s / 60:g} min",
            "active_now": self.active_now(),
            "idle_limit_s": self.idle_limit(),
            "guards": {
                "free_min_mb": FREE_MIN_MB,
                "swap_max_mb": WARM_SWAP_MAX_MB,
                "pressure": "normal only",
                "ollama": "no model loaded",
                "mediaapp": "not transcribing",
                "every_s": CHECK_EVERY_S,
            },
            "last_check": self.last,
            "loaded": bool(engine and engine.loaded),
            "rss_mb": self.last_rss_mb,
            "first_rss_mb": self.first_rss_mb,
        }
