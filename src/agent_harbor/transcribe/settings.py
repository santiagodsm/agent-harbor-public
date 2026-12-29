"""Configuration of `transcribe-svc` (paths, port, limits, models). Read from the environment.

Everything lives on the internal disk under the app home (CLAUDE.md storage split): the job table
`data/transcribe.sqlite`, the staging dir `tmp/transcribe/`, the model cache `models/hf/` (own copy,
transcriber decision 3: no coupling to MediaApp's cache on HomeData) and the token file
`config/transcribe.token`. Inputs and outputs may be on HomeData, only under
`/Volumes/HomeData/agent-harbor/`, behind the volume UUID guard and homedata_io timeouts.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.config import DEFAULT_HARBOR_HOME, HOMEDATA_MOUNT, HOMEDATA_UUID, ConfigError

# 127.0.0.1 only. 8740 coordinator, 8745 harbor-files, 8746 transcribe-svc (OPERATIONS 22).
DEFAULT_TRANSCRIBE_PORT = 8746
SERVICE_NAME = "transcribe-svc"
LAUNCHD_LABEL = "com.agentharbor.transcribe"

# Allowed model names -> Hugging Face repo with MLX weights. Only DEFAULT_MODEL is fetched at
# deploy; a job asking for a model that is not in the cache fails with "model not installed".
MODELS = {
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "small": "mlx-community/whisper-small-mlx",
}
DEFAULT_MODEL = "large-v3-turbo"

# Neighbours, read-only status endpoints (transcriber decision 5). Fixed: never configurable to
# anything but these two GETs.
MEDIAAPP_STATUS_URL = "http://127.0.0.1:8787/api/status"
OLLAMA_PS_URL = "http://127.0.0.1:11434/api/ps"


def _f(env: Mapping[str, str], name: str, lo: float, hi: float) -> float | None:
    if not env.get(name):
        return None
    v = float(env[name])
    if not lo <= v <= hi:
        raise ConfigError(f"{name} must be between {lo:g} and {hi:g}")
    return v


@dataclass(frozen=True)
class TranscribeConfig:
    home: Path = DEFAULT_HARBOR_HOME
    port: int = DEFAULT_TRANSCRIBE_PORT
    homedata_mount: Path = HOMEDATA_MOUNT
    homedata_uuid: str = HOMEDATA_UUID
    homedata_timeout_s: float = 5.0  # small HomeData calls; copies get 30 s + 1 s per 20 MB
    default_model: str = DEFAULT_MODEL
    # ---- resource guards (design: "before each job ... wait") ----
    swap_max_mb: float = 2048.0
    disk_min_free_gb: float = 5.0
    ollama_large_mb: float = 4096.0  # an Ollama model at or above this size counts as "large"
    guard_poll_s: float = 30.0
    guard_max_wait_s: float = 3600.0  # then the job fails with an error file ("waited too long")
    neighbour_timeout_s: float = 5.0
    # ---- limits per job ----
    max_audio_s: float = 2 * 3600.0  # audio longer than 2 h is refused (callers chunk, FP 6 step 4)
    max_input_bytes: int = 1024 * 1024 * 1024
    ffmpeg_timeout_s: float = 300.0
    # wall clock of one transcription: base + factor x audio length, never above the hard cap
    job_timeout_base_s: float = 180.0
    job_timeout_factor: float = 1.5
    job_timeout_max_s: float = 3 * 3600.0
    child_start_timeout_s: float = 120.0
    idle_unload_s: float = 600.0  # stop the MLX child (frees all its memory) after 10 idle minutes
    # ---- MLX memory (target: peak under 4 GB) ----
    mlx_memory_limit_mb: int = 3584
    mlx_cache_limit_mb: int = 256
    peak_warn_mb: int = 4096
    max_queue: int = 50
    keep_days: int = 30  # finished job rows pruned after this
    extra_roots: tuple[Path, ...] = field(default_factory=tuple)

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "transcribe.sqlite"

    @property
    def staging_dir(self) -> Path:
        return self.home / "tmp" / "transcribe"

    @property
    def model_cache(self) -> Path:
        """HF_HUB_CACHE of this service (internal disk, own copy)."""
        return self.home / "models" / "hf" / "hub"

    @property
    def token_path(self) -> Path:
        return self.home / "config" / "transcribe.token"

    @property
    def homedata_root(self) -> Path:
        return self.homedata_mount / "agent-harbor"

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        """Inputs and outputs must be under one of these (anything else is refused)."""
        return (
            self.home / "tmp",
            self.home / "spool",
            self.home / "transcripts",
            self.homedata_root,
            *self.extra_roots,
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> TranscribeConfig:
        env = os.environ if env is None else env
        kw: dict = {}
        if env.get("HARBOR_HOME"):
            kw["home"] = Path(env["HARBOR_HOME"])
        if env.get("HARBOR_TRANSCRIBE_PORT"):
            port = int(env["HARBOR_TRANSCRIBE_PORT"])
            if not 1024 < port < 65536:
                raise ConfigError("HARBOR_TRANSCRIBE_PORT must be between 1025 and 65535")
            kw["port"] = port
        if env.get("HARBOR_TRANSCRIBE_MODEL"):
            if env["HARBOR_TRANSCRIBE_MODEL"] not in MODELS:
                raise ConfigError(f"HARBOR_TRANSCRIBE_MODEL must be one of {', '.join(MODELS)}")
            kw["default_model"] = env["HARBOR_TRANSCRIBE_MODEL"]
        v = _f(env, "HARBOR_TRANSCRIBE_GUARD_MAX_WAIT_S", 0, 24 * 3600)
        if v is not None:
            kw["guard_max_wait_s"] = v
        v = _f(env, "HARBOR_TRANSCRIBE_MLX_MEMORY_MB", 512, 4096)  # never above the 4 GB target
        if v is not None:
            kw["mlx_memory_limit_mb"] = int(v)
        # The HomeData mount/UUID and the neighbour URLs are deliberately not overridable.
        return cls(**kw)
