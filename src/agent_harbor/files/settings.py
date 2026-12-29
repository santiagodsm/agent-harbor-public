"""Configuration of the `harbor-files` service (paths, port, limits). Read from the environment.

Everything the service keeps lives on the internal disk under the app home, except the library
and its inbox, which live on HomeData behind the volume UUID guard (CLAUDE.md storage split).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.config import DEFAULT_HARBOR_HOME, HOMEDATA_MOUNT, HOMEDATA_UUID, ConfigError

# 127.0.0.1 only. 8740 is the coordinator's worker API; 8745 keeps clear of it.
DEFAULT_FILES_PORT = 8745
# Root of everything the pipeline writes on HomeData, relative to the mount (FP decision 4).
HOMEDATA_ROOT_REL = "agent-harbor"


@dataclass(frozen=True)
class FilesConfig:
    home: Path = DEFAULT_HARBOR_HOME
    port: int = DEFAULT_FILES_PORT
    homedata_mount: Path = HOMEDATA_MOUNT
    homedata_uuid: str = HOMEDATA_UUID
    # every small HomeData call (stat, rename, unlink, small writes) is bounded by this
    homedata_timeout_s: float = 5.0
    # the UUID guard runs diskutil (15 s own limit); its result is reused this long
    guard_ttl_s: float = 30.0
    # largest file accepted (FP decision 13 is Telegram's 20 MB; other callers may send more)
    max_file_bytes: int = 512 * 1024 * 1024
    spool_scan_s: float = 5.0
    index_min_interval_s: float = 300.0  # FP 8.3: index files at most every 5 minutes
    keep_days: int = 30  # spool done/ and bad/ pruned after this
    # resource gates before heavy steps (FP 3.5)
    swap_max_mb: float = 2048.0
    disk_min_free_gb: float = 10.0
    # ---- W18 (task 0052): age encryption at rest and the auto-file threshold (FP decisions 6, 8)
    # `age` binary; None = the first of crypto.AGE_CANDIDATES that exists (Homebrew paths: launchd
    # has no /opt/homebrew/bin on PATH)
    age_bin: Path | None = None
    # public key(s) the library is encrypted to; None = <home>/config/files-age-recipients.txt
    age_recipients: Path | None = None
    # Keychain item (service name) holding the age PRIVATE key; read only to decrypt ([Send],
    # /reprocess of an encrypted file), with a timeout, never prompting (NIGHT_PLAN Q7)
    age_identity_item: str = "agent-harbor-files-age-identity"
    # FP decision 8: auto-file after AUTO_MIN_CONFIRMED human decisions with >= 90% accepted
    # unchanged, at confidence >= 0.85 (except sensitive files and new subfolders). False = always ask.
    auto_file: bool = True

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "files.sqlite"

    @property
    def spool_in(self) -> Path:
        return self.home / "spool" / "files-in"

    @property
    def spool_out(self) -> Path:
        return self.home / "spool" / "files-out"

    @property
    def age_recipients_path(self) -> Path:
        return self.age_recipients or self.home / "config" / "files-age-recipients.txt"

    @property
    def tmp_dir(self) -> Path:
        """Callers download here (FP 4 step 1); payload paths are accepted under it."""
        return self.home / "tmp"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> FilesConfig:
        env = os.environ if env is None else env
        kw: dict = {}
        if env.get("HARBOR_HOME"):
            kw["home"] = Path(env["HARBOR_HOME"])
        if env.get("HARBOR_FILES_PORT"):
            port = int(env["HARBOR_FILES_PORT"])
            if not 1024 < port < 65536:
                raise ConfigError("HARBOR_FILES_PORT must be between 1025 and 65535")
            kw["port"] = port
        if env.get("HARBOR_HOMEDATA_TIMEOUT_S"):
            t = float(env["HARBOR_HOMEDATA_TIMEOUT_S"])
            if not 0.1 <= t <= 60:
                raise ConfigError("HARBOR_HOMEDATA_TIMEOUT_S must be between 0.1 and 60 s")
            kw["homedata_timeout_s"] = t
        # W18: the auto-file switch (FP decision 8); anything but 0/false/no/off keeps it on
        if env.get("HARBOR_FILES_AUTO_FILE", "").strip().lower() in ("0", "false", "no", "off"):
            kw["auto_file"] = False
        if env.get("HARBOR_FILES_AGE_BIN"):
            kw["age_bin"] = Path(env["HARBOR_FILES_AGE_BIN"])
        # The mount and UUID are deliberately NOT overridable from the environment: a wrong value
        # could only make the guard pass on the wrong disk.
        return cls(**kw)
