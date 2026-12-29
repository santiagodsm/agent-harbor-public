"""Every HomeData access of harbor-files: UUID guard first, bounded time, fail closed.

Rules (CLAUDE.md "Fail closed" and "HomeData access never blocks", FP section 3.5):

- Before any HomeData operation the volume UUID guard must pass (volume_guard.require_volume on
  the mount). Its result is reused for `guard_ttl_s`; any failure clears it. The guard never
  creates the mount; if it fails we stop. Nothing ever falls back to the internal disk.
- Each operation runs through `homedata_io.run_sync` (own daemon thread, hard timeout, at most 4
  outstanding calls). Copies get a size-scaled limit: 30 s + 1 s per 20 MB (as the backup copy).
- A timeout, a stuck drive or a failed guard all become `DriveUnavailable("drive not
  responding")`. Callers keep the work queued and retry; they never write elsewhere.
- Every path is relative to the mount, must start with `agent-harbor/` and has no `..` part.
- Copies write `<dest>.partial-<tag>`, flush + fsync, read the partial back, compare SHA-256, and
  only then rename to the final name. A wrong hash removes the partial and raises HashMismatch.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from agent_harbor import homedata_io
from agent_harbor.files.settings import HOMEDATA_ROOT_REL
from agent_harbor.volume_guard import VolumeUnavailable, require_volume

log = logging.getLogger("agent_harbor.files.homedata")

CHUNK = 1024 * 1024
DRIVE_MESSAGE = "drive not responding"


class DriveUnavailable(RuntimeError):
    """HomeData is missing, is the wrong volume, or did not answer in time. Fail closed."""

    def __init__(self, detail: str = ""):
        super().__init__(DRIVE_MESSAGE + (f" ({detail})" if detail else ""))
        self.detail = detail


class HashMismatch(OSError):
    """The bytes read back from HomeData do not have the expected SHA-256."""


class DestinationConflict(OSError):
    """The destination exists with different content; never overwritten."""


def copy_timeout(size: int, base_s: float = 30.0) -> float:
    return base_s + size / (20 * 1024 * 1024)


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


class HomeData:
    def __init__(
        self,
        mount: Path,
        expected_uuid: str,
        *,
        timeout_s: float = 5.0,
        guard_ttl_s: float = 30.0,
        guard: Callable[[], object] | None = None,
        guard_timeout_s: float = 20.0,
        copy_base_s: float = 30.0,
    ):
        self.mount = Path(mount)
        self.expected_uuid = expected_uuid
        self.timeout_s = timeout_s
        self.guard_ttl_s = guard_ttl_s
        self.guard_timeout_s = guard_timeout_s
        self.copy_base_s = copy_base_s
        self._guard = guard or (lambda: require_volume(self.mount, self.expected_uuid))
        self._ok_until = 0.0
        self._lock = threading.Lock()
        self.last_status = "unknown"  # ok | not responding | unknown (for /v1/health, never blocks)
        self.last_error: str | None = None

    # ---- guard -----------------------------------------------------------------------------

    def check(self) -> None:
        """Raise DriveUnavailable unless the UUID guard passed within guard_ttl_s."""
        with self._lock:
            if time.monotonic() < self._ok_until:
                return
        try:
            homedata_io.run_sync(self._guard, timeout=self.guard_timeout_s)
        except (homedata_io.DriveNotResponding, VolumeUnavailable, OSError) as e:
            self._fail(str(e))
            raise DriveUnavailable(str(e)) from e
        with self._lock:
            self._ok_until = time.monotonic() + self.guard_ttl_s
        self.last_status, self.last_error = "ok", None

    def _fail(self, detail: str) -> None:
        with self._lock:
            self._ok_until = 0.0
        self.last_status, self.last_error = "not responding", detail
        log.warning("HomeData unavailable: %s", detail)

    def path(self, rel: PurePosixPath | str) -> Path:
        """Absolute path for a relative pipeline path; refuses anything outside agent-harbor/."""
        r = PurePosixPath(rel)
        if r.is_absolute() or ".." in r.parts or not r.parts or r.parts[0] != HOMEDATA_ROOT_REL:
            raise ValueError(f"refusing HomeData path {rel!s}")
        return self.mount.joinpath(*r.parts)

    def _run(self, fn: Callable, *args, timeout: float | None = None):
        """Guard, then run `fn` with a hard time limit. Drive problems -> DriveUnavailable."""
        self.check()
        try:
            return homedata_io.run_sync(fn, *args, timeout=timeout or self.timeout_s)
        except homedata_io.DriveNotResponding as e:
            self._fail(str(e))
            raise DriveUnavailable(str(e)) from e

    # ---- operations (each body runs in a homedata_io thread) --------------------------------

    def _copy_file(self, src: Path, partial: Path) -> None:
        """Plain streaming copy with fsync. Separate method so tests can inject a corruption."""
        with open(src, "rb") as fi, open(partial, "wb") as fo:
            while True:
                b = fi.read(CHUNK)
                if not b:
                    break
                fo.write(b)
            fo.flush()
            os.fsync(fo.fileno())

    def _copy_verify(self, src: Path, dest: Path, expected: str, tag: str) -> str:
        if dest.exists():
            # idempotent resume: a copy finished before a crash is accepted if its bytes match
            if sha256_file(dest) == expected:
                return "exists"
            raise DestinationConflict(f"{dest.name} already exists with different content")
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(f"{dest.name}.partial-{tag}")
        try:
            self._copy_file(src, partial)
            got = sha256_file(partial)  # read back from HomeData, not from memory
            if got != expected:
                raise HashMismatch(f"copy of {src.name} has sha256 {got[:12]}, expected {expected[:12]}")
            os.replace(partial, dest)
        finally:
            if partial.exists():
                partial.unlink()
        return "copied"

    def copy_in(self, src: Path, rel_dest: PurePosixPath, expected_sha: str, size: int, tag: str) -> str:
        """Internal-disk file -> HomeData, verified. Returns 'copied' or 'exists'."""
        return self._run(
            self._copy_verify,
            Path(src),
            self.path(rel_dest),
            expected_sha,
            tag,
            timeout=copy_timeout(size, self.copy_base_s),
        )

    def copy_within(
        self, rel_src: PurePosixPath, rel_dest: PurePosixPath, expected_sha: str, size: int, tag: str
    ) -> str:
        """HomeData -> HomeData (inbox -> library), verified."""
        return self._run(
            self._copy_verify,
            self.path(rel_src),
            self.path(rel_dest),
            expected_sha,
            tag,
            timeout=copy_timeout(size, self.copy_base_s),
        )

    def copy_out(self, rel_src: PurePosixPath, dest: Path, expected_sha: str, size: int, tag: str) -> str:
        """HomeData -> internal disk, verified the same way. Used by W9 lanes (staging copy:
        processors work only on `dest`, never on HomeData, FP 3.5) and W10 [Send] (a filed copy
        handed to the caller). `dest` must not exist yet, or hold exactly these bytes."""
        return self._run(
            self._copy_verify,
            self.path(rel_src),
            Path(dest),
            expected_sha,
            tag,
            timeout=copy_timeout(size, self.copy_base_s),
        )

    def sha256(self, rel: PurePosixPath, size: int = 0) -> str | None:
        p = self.path(rel)
        return self._run(
            lambda: sha256_file(p) if p.is_file() else None, timeout=copy_timeout(size, self.copy_base_s)
        )

    def exists(self, rel: PurePosixPath) -> bool:
        p = self.path(rel)
        return bool(self._run(p.exists))

    def unlink(self, rel: PurePosixPath) -> None:
        p = self.path(rel)
        self._run(lambda: p.unlink(missing_ok=True))

    def move(self, rel_src: PurePosixPath, rel_dest: PurePosixPath) -> None:
        """Rename on the same volume (inbox -> inbox/_trash). Missing source is not an error."""
        s, d = self.path(rel_src), self.path(rel_dest)

        def mv() -> None:
            if not s.exists():
                return
            d.parent.mkdir(parents=True, exist_ok=True)
            os.replace(s, d)

        self._run(mv)

    def write_bytes(self, rel: PurePosixPath, data: bytes) -> None:
        """Atomic small write: `.tmp-<pid>` then rename (sidecars, index files)."""
        p = self.path(rel)

        def w() -> None:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)

        self._run(w, timeout=copy_timeout(len(data), self.copy_base_s))
