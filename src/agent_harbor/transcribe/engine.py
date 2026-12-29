"""Parent side of the MLX child process (see child.py).

Why a child process: a Python thread stuck in MLX cannot be stopped, but a process can be killed.
So the hard wall-clock timeout per job is real (kill), a crash in Metal does not take the service
down, and stopping the child returns every byte of model and Metal memory to the system (idle
unload after 10 minutes, design notes section 2). The child is started lazily on the first job and
reused while jobs keep coming (model loaded once).

This module never imports mlx. `mlx_available()` only looks for the packages (find_spec), so a
service venv without the `transcribe` extra reports "not ready" instead of crashing.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from agent_harbor.transcribe.settings import MODELS, TranscribeConfig

log = logging.getLogger("agent_harbor.transcribe.engine")

# MediaApp's hard-won decoding options (design notes section 2): mlx-whisper has no VAD; without
# these it invents text in silence.
DECODE_OPTIONS = {
    "condition_on_previous_text": False,
    "compression_ratio_threshold": 2.4,
    "logprob_threshold": -1.0,
    "no_speech_threshold": 0.6,
    "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
    "word_timestamps": True,
    "hallucination_silence_threshold": 2.0,
}


class EngineError(RuntimeError):
    """The child failed to start, died, or reported an error for this job."""


class EngineTimeout(EngineError):
    """The job ran past its wall-clock limit; the child was killed."""


def mlx_available() -> tuple[bool, str]:
    for mod in ("mlx", "mlx_whisper"):
        try:
            if importlib.util.find_spec(mod) is None:
                return False, f"{mod} is not installed (install the 'transcribe' extra in this venv)"
        except (ImportError, ValueError) as e:
            return False, f"{mod} lookup failed: {e}"
    return True, "ok"


def model_path(cfg: TranscribeConfig, name: str) -> Path | None:
    """Local snapshot dir of a model in this service's own cache, or None if not fetched."""
    repo = MODELS.get(name)
    if not repo:
        return None
    snaps = cfg.model_cache / ("models--" + repo.replace("/", "--")) / "snapshots"
    try:
        for d in sorted(snaps.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if (d / "config.json").is_file() and any(
                (d / w).is_file() for w in ("weights.safetensors", "weights.npz")
            ):
                return d
    except OSError:
        return None
    return None


def job_timeout(cfg: TranscribeConfig, audio_s: float) -> float:
    return min(cfg.job_timeout_max_s, cfg.job_timeout_base_s + cfg.job_timeout_factor * audio_s)


class ChildEngine:
    def __init__(self, cfg: TranscribeConfig, argv: list[str] | None = None, env: dict | None = None):
        self.cfg = cfg
        self.argv = argv or [sys.executable, "-m", "agent_harbor.transcribe.child"]
        self.extra_env = env or {}
        self.proc: subprocess.Popen | None = None
        self._lines: queue.Queue = queue.Queue()
        self.last_used = 0.0
        self.mlx_version: str | None = None

    @property
    def loaded(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.loaded else None

    def _reader(self, proc: subprocess.Popen, q: queue.Queue) -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                q.put(line)
        except (OSError, ValueError):  # pipe closed by kill()
            pass
        q.put(None)  # EOF: the child is gone

    def _next(self, timeout: float) -> dict:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty as e:
            raise EngineTimeout(f"no answer from the MLX child within {timeout:g} s") from e
        if line is None:
            raise EngineError("the MLX child exited")
        try:
            return json.loads(line)
        except ValueError as e:
            raise EngineError(f"bad line from the MLX child: {line[:100]!r}") from e

    def start(self) -> None:
        if self.loaded:
            return
        env = dict(os.environ)
        env.update(
            {
                "HF_HUB_OFFLINE": "1",
                "HF_HUB_CACHE": str(self.cfg.model_cache),
                "HF_HUB_DISABLE_TELEMETRY": "1",
                "TRANSCRIBE_MLX_MEMORY_MB": str(self.cfg.mlx_memory_limit_mb),
                "TRANSCRIBE_MLX_CACHE_MB": str(self.cfg.mlx_cache_limit_mb),
                "PYTHONUNBUFFERED": "1",
            }
        )
        env.update(self.extra_env)
        self._lines = queue.Queue()
        self.proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            env=env,
            cwd=str(self.cfg.home) if self.cfg.home.is_dir() else None,
        )
        threading.Thread(
            target=self._reader, args=(self.proc, self._lines), name="mlx-child-reader", daemon=True
        ).start()
        try:
            hello = self._next(self.cfg.child_start_timeout_s)
        except EngineError:
            self.kill()
            raise
        if not hello.get("ready"):
            self.kill()
            raise EngineError(str(hello.get("error") or "the MLX child did not start"))
        self.mlx_version = hello.get("mlx")
        self.last_used = time.monotonic()
        log.info("MLX child started (pid %s, mlx %s)", self.proc.pid, self.mlx_version)

    def run(self, audio_f32: Path, model_dir: Path, options: dict, timeout: float) -> dict:
        """One transcription. Kills the child on timeout (EngineTimeout) or if it dies."""
        self.start()
        assert self.proc and self.proc.stdin
        req = {"op": "job", "audio_f32": str(audio_f32), "model_path": str(model_dir), "options": options}
        try:
            self.proc.stdin.write(json.dumps(req) + "\n")
            self.proc.stdin.flush()
            ans = self._next(timeout)
        except EngineTimeout:
            log.warning("transcription ran past %.0f s; killing the MLX child", timeout)
            self.kill()
            raise
        except (EngineError, OSError) as e:
            self.kill()
            raise EngineError(str(e)) from e
        finally:
            self.last_used = time.monotonic()
        if not ans.get("ok"):
            raise EngineError(str(ans.get("error") or "transcription failed"))
        return ans

    def maybe_unload(self, now: float | None = None) -> bool:
        """Stop the child after idle_unload_s without jobs (frees all its memory)."""
        now = time.monotonic() if now is None else now
        if self.loaded and now - self.last_used >= self.cfg.idle_unload_s:
            log.info("MLX child idle for %.0f s; stopping it", now - self.last_used)
            self.stop()
            return True
        return False

    def stop(self, timeout: float = 5.0) -> None:
        if not self.proc:
            return
        if self.proc.poll() is None:
            try:
                assert self.proc.stdin
                self.proc.stdin.write(json.dumps({"op": "exit"}) + "\n")
                self.proc.stdin.flush()
                self.proc.stdin.close()
                self.proc.wait(timeout)
            except (OSError, subprocess.TimeoutExpired, AssertionError):
                pass
        self.kill()

    def kill(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        if p.poll() is None:
            p.kill()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                log.error("MLX child %s did not exit after SIGKILL", p.pid)
        for f in (p.stdin, p.stdout):
            try:
                if f:
                    f.close()
            except OSError:
                pass
