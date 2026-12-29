"""Local model runtime for the worker (Phase 5, decision D5). Worker side only.

Two backends, both reached only on 127.0.0.1:

- ``mlx`` (MacBook, 64 GB): ``mlx_lm.server`` from a configured Python (mlx-lm installed there),
  started on demand by the worker on 127.0.0.1 with weights from the local Hugging Face cache
  (``HF_HUB_OFFLINE=1``: nothing is ever downloaded), OpenAI-compatible
  ``/v1/chat/completions``, stopped after ``idle_s`` without requests and when the worker stops.
- ``ollama`` (Mac mini, 16 GB, also runs the coordinator and other services): the already
  running Ollama on 127.0.0.1:11434, native ``/api/chat`` (OpenAI-style messages) with a short
  ``keep_alive`` so the model leaves memory soon after use, plus an explicit unload
  (``keep_alive: 0``) after each task.

Resource guards run before every load: the model must be in the configured allowlist, its
nominal size must not exceed ``max_params_b`` (8 on the mini), the memory macOS reports as
available (``kern.memorystatus_level`` percent of ``hw.memsize``) must exceed the model's size
plus ``reserve_gb``, and the memory pressure level must be normal. Otherwise the run is refused
and the coordinator escalates to Claude.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

log = logging.getLogger("agent_harbor.worker.local")

GIB = 1024**3
LOOPBACK = "127.0.0.1"


@dataclass(frozen=True)
class LocalModel:
    id: str  # mlx: Hugging Face repo id in the local cache; ollama: model tag
    backend: str  # mlx | ollama
    params_b: float  # nominal parameter count in billions (the "8b" in qwen3:8b)
    size_gb: float  # weights in memory, GB (measured from the cache / `ollama list`)


@dataclass(frozen=True)
class LocalConfig:
    enabled: bool = False
    backend: str = "mlx"
    models: tuple[LocalModel, ...] = ()
    max_params_b: float = 80.0
    reserve_gb: float = 8.0
    port: int = 8741  # mlx_lm.server port (loopback only)
    ollama_url: str = "http://127.0.0.1:11434"
    keep_alive: str = "30s"
    idle_s: float = 600.0
    start_timeout_s: float = 300.0
    request_timeout_s: float = 300.0
    max_tokens: int = 1024
    num_ctx: int = 4096  # ollama context window: bounded prompts stay under ~2k tokens; smaller KV cache
    mlx_python: str = str(Path.home() / "agent-system" / "mlx-venv" / "bin" / "python")
    hf_home: Path = Path.home() / ".cache" / "huggingface"
    log_path: Path = Path.home() / "agent-system" / "logs" / "mlx-server.log"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> LocalConfig:
        """HARBOR_LOCAL_ENABLED=1, HARBOR_LOCAL_BACKEND=mlx|ollama, HARBOR_LOCAL_MODELS (JSON list of
        {id, params_b, size_gb}), HARBOR_LOCAL_MAX_PARAMS_B, HARBOR_LOCAL_RESERVE_GB,
        HARBOR_LOCAL_IDLE_S, HARBOR_LOCAL_KEEP_ALIVE, HARBOR_MLX_PYTHON, HARBOR_MLX_PORT."""
        env = os.environ if env is None else env
        if env.get("HARBOR_LOCAL_ENABLED", "").strip() != "1":
            return cls()
        backend = env.get("HARBOR_LOCAL_BACKEND", "mlx").strip()
        if backend not in ("mlx", "ollama"):
            raise ValueError("HARBOR_LOCAL_BACKEND must be mlx or ollama")
        defaults = MLX_DEFAULT_MODELS if backend == "mlx" else OLLAMA_DEFAULT_MODELS
        models = defaults
        if env.get("HARBOR_LOCAL_MODELS"):
            raw = json.loads(env["HARBOR_LOCAL_MODELS"])
            models = tuple(
                LocalModel(str(m["id"]), backend, float(m["params_b"]), float(m["size_gb"])) for m in raw
            )
        kw: dict = {"enabled": True, "backend": backend, "models": models}
        if backend == "ollama":
            kw.update(max_params_b=8.0, reserve_gb=4.0)  # 2 GiB let qwen3:8b push pressure to warning (bench)
        for key, name, conv in (
            ("HARBOR_LOCAL_MAX_PARAMS_B", "max_params_b", float),
            ("HARBOR_LOCAL_RESERVE_GB", "reserve_gb", float),
            ("HARBOR_LOCAL_IDLE_S", "idle_s", float),
            ("HARBOR_LOCAL_KEEP_ALIVE", "keep_alive", str),
            ("HARBOR_MLX_PYTHON", "mlx_python", str),
            ("HARBOR_MLX_PORT", "port", int),
        ):
            if env.get(key):
                kw[name] = conv(env[key])
        if backend == "ollama" and kw["max_params_b"] > 8.0:
            raise ValueError("the mini never runs models above 8B parameters")
        return cls(**kw)


# Measured 2026-10-26: MLX snapshot sizes in ~/.cache/huggingface/hub. qwen3:8b: the size Ollama
# reported loaded at num_ctx 4096 in the benchmark (5.92 GB, `ollama ps`; `ollama list` shows only
# the 5.2 GB of weights). Guard on the mini: 5.92 GB + 4 GiB reserve = 9.51 GiB available needed
# (the passing benchmark run started at 9.8 GiB and stayed at normal pressure).
MLX_DEFAULT_MODELS = (
    LocalModel("mlx-community/Qwen3-30B-A3B-Instruct-2507-4bit", "mlx", 30.0, 17.2),
    LocalModel("mlx-community/Qwen3-1.7B-4bit", "mlx", 1.7, 1.0),
)
OLLAMA_DEFAULT_MODELS = (LocalModel("qwen3:8b", "ollama", 8.0, 5.92),)


@dataclass
class MemoryInfo:
    total_bytes: int
    available_bytes: int
    pressure_level: int  # kern.memorystatus_vm_pressure_level: 1 normal, 2 warning, 4 critical

    def as_dict(self) -> dict:
        return {
            "total_gb": round(self.total_bytes / GIB, 1),
            "available_gb": round(self.available_bytes / GIB, 1),
            "pressure_level": self.pressure_level,
        }


def _sysctl(name: str) -> int:
    out = subprocess.run(
        ["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=10, check=True
    ).stdout
    return int(out.strip())


def read_memory() -> MemoryInfo:
    total = _sysctl("hw.memsize")
    level = _sysctl("kern.memorystatus_level")  # percent of memory macOS considers free
    pressure = _sysctl("kern.memorystatus_vm_pressure_level")
    return MemoryInfo(total, total * level // 100, pressure)


@dataclass
class GuardResult:
    ok: bool
    reason: str
    memory: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "reason": self.reason, "memory": self.memory}


def check_guard(
    cfg: LocalConfig, model_id: str, mem: MemoryInfo, already_loaded: bool = False
) -> GuardResult:
    m = next((x for x in cfg.models if x.id == model_id), None)
    md = mem.as_dict()
    if not cfg.enabled:
        return GuardResult(False, "local models are not enabled on this worker", md)
    if m is None:
        return GuardResult(False, f"model {model_id} is not in this worker's allowlist", md)
    if m.backend != cfg.backend:
        return GuardResult(False, f"model {model_id} is for the {m.backend} backend", md)
    if m.params_b > cfg.max_params_b:
        return GuardResult(
            False, f"model {model_id} has {m.params_b:g}B parameters; limit here {cfg.max_params_b:g}B", md
        )
    if mem.pressure_level != 1:
        return GuardResult(False, f"memory pressure level {mem.pressure_level} (not normal)", md)
    need = (0.0 if already_loaded else m.size_gb * 1e9) + cfg.reserve_gb * GIB
    if mem.available_bytes < need:
        return GuardResult(
            False,
            f"available memory {mem.available_bytes / GIB:.1f} GiB < needed {need / GIB:.1f} GiB "
            f"(model {m.size_gb:g} GB + reserve {cfg.reserve_gb:g} GiB)",
            md,
        )
    return GuardResult(True, "ok", md)


class LocalUnavailable(RuntimeError):
    """The runtime could not serve the request (guard refusal, start failure, HTTP error)."""


@dataclass
class ChatResult:
    text: str
    latency_ms: int
    prompt_tokens: int | None
    completion_tokens: int | None


class LocalRuntime:
    def __init__(
        self,
        cfg: LocalConfig,
        http: httpx.Client | None = None,
        memory: Callable[[], MemoryInfo] = read_memory,
        clock: Callable[[], float] = time.monotonic,
        popen=subprocess.Popen,
    ):
        self.cfg = cfg
        self.http = http or httpx.Client(timeout=httpx.Timeout(cfg.request_timeout_s), trust_env=False)
        self.memory = memory
        self.clock = clock
        self.popen = popen
        self.proc = None  # mlx_lm.server process
        self.loaded: str | None = None
        self.last_used = 0.0

    # ---- availability ----------------------------------------------------------------------

    def model_present(self, m: LocalModel) -> bool:
        if m.backend == "mlx":
            d = self.cfg.hf_home / "hub" / ("models--" + m.id.replace("/", "--")) / "snapshots"
            try:
                return any(any(s.glob("*.safetensors")) for s in d.iterdir())
            except OSError:
                return False
        try:
            r = self.http.get(f"{self.cfg.ollama_url}/api/tags", timeout=5)
            return r.status_code == 200 and any(x.get("name") == m.id for x in r.json().get("models", []))
        except (httpx.HTTPError, ValueError):
            return False

    def available_models(self) -> list[str]:
        if not self.cfg.enabled:
            return []
        return [
            m.id for m in self.cfg.models if m.params_b <= self.cfg.max_params_b and self.model_present(m)
        ]

    # ---- lifecycle ---------------------------------------------------------------------------

    def guard(self, model_id: str) -> GuardResult:
        try:
            mem = self.memory()
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            return GuardResult(False, f"cannot read memory state: {e}")
        return check_guard(self.cfg, model_id, mem, already_loaded=self.loaded == model_id)

    def _base(self) -> str:
        return f"http://{LOOPBACK}:{self.cfg.port}"

    def _alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self, model_id: str) -> None:
        """mlx: start (or switch) mlx_lm.server on 127.0.0.1 and wait until it answers."""
        if self.cfg.backend != "mlx":
            return
        if self._alive() and self.loaded == model_id:
            return
        self.stop()
        self.cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(Path.home()),
            "HF_HOME": str(self.cfg.hf_home),
            "HF_HUB_OFFLINE": "1",  # never download weights
            "TRANSFORMERS_OFFLINE": "1",
        }
        cmd = [
            self.cfg.mlx_python,
            "-m",
            "mlx_lm.server",
            "--model",
            model_id,
            "--host",
            LOOPBACK,
            "--port",
            str(self.cfg.port),
            "--chat-template-args",
            json.dumps({"enable_thinking": False}),
            "--max-tokens",
            str(self.cfg.max_tokens),
            "--log-level",
            "WARNING",
        ]
        with open(self.cfg.log_path, "ab") as logf:
            self.proc = self.popen(
                cmd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, env=env, start_new_session=True
            )
        self.loaded = model_id
        deadline = self.clock() + self.cfg.start_timeout_s
        while self.clock() < deadline:
            if not self._alive():
                self.loaded = None
                raise LocalUnavailable(f"mlx_lm.server exited during start (see {self.cfg.log_path})")
            try:
                if self.http.get(f"{self._base()}/v1/models", timeout=2).status_code == 200:
                    log.info("mlx_lm.server ready on %s with %s", self._base(), model_id)
                    self.last_used = self.clock()
                    return
            except httpx.HTTPError:
                pass
            time.sleep(1.0)
        self.stop()
        raise LocalUnavailable("mlx_lm.server did not become ready in time")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                self.proc.wait(timeout=5)
            log.info("mlx_lm.server stopped")
        self.proc = None
        self.loaded = None

    def unload(self, model_id: str) -> None:
        """ollama: ask the server to drop the model now (keep_alive 0)."""
        if self.cfg.backend != "ollama":
            return
        try:
            self.http.post(
                f"{self.cfg.ollama_url}/api/generate", json={"model": model_id, "keep_alive": 0}, timeout=30
            )
        except httpx.HTTPError as e:
            log.warning("ollama unload of %s failed: %s", model_id, e)

    def reap_idle(self) -> bool:
        """Stop the mlx server once it has been idle for idle_s. True if it was stopped."""
        if self._alive() and self.clock() - self.last_used >= self.cfg.idle_s:
            log.info("mlx_lm.server idle for %.0fs; stopping", self.clock() - self.last_used)
            self.stop()
            return True
        return False

    # ---- inference ----------------------------------------------------------------------------

    def chat(self, model_id: str, messages: list[dict], max_tokens: int | None = None) -> ChatResult:
        max_tokens = max_tokens or self.cfg.max_tokens
        t0 = time.monotonic()
        try:
            if self.cfg.backend == "mlx":
                self.ensure(model_id)
                r = self.http.post(
                    f"{self._base()}/v1/chat/completions",
                    json={
                        "model": model_id,
                        "messages": messages,
                        "temperature": 0.0,
                        "max_tokens": max_tokens,
                        "chat_template_kwargs": {"enable_thinking": False},
                    },
                )
                r.raise_for_status()
                data = r.json()
                text = data["choices"][0]["message"]["content"] or ""
                u = data.get("usage") or {}
                pt, ct = u.get("prompt_tokens"), u.get("completion_tokens")
            else:
                r = self.http.post(
                    f"{self.cfg.ollama_url}/api/chat",
                    json={
                        "model": model_id,
                        "messages": messages,
                        "stream": False,
                        "think": False,
                        "keep_alive": self.cfg.keep_alive,
                        "options": {"temperature": 0, "num_predict": max_tokens, "num_ctx": self.cfg.num_ctx},
                    },
                )
                r.raise_for_status()
                data = r.json()
                text = (data.get("message") or {}).get("content") or ""
                pt, ct = data.get("prompt_eval_count"), data.get("eval_count")
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
            raise LocalUnavailable(f"{self.cfg.backend} request failed: {type(e).__name__}: {e}") from e
        finally:
            self.last_used = self.clock()
        return ChatResult(text, int((time.monotonic() - t0) * 1000), pt, ct)
