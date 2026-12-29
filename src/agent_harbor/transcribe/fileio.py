"""Path policy, staging copy in, atomic outputs and markers out.

- Inputs and outputs must be absolute paths under `TranscribeConfig.allowed_roots` (app tmp/,
  spool/, transcripts/ and /Volumes/HomeData/agent-harbor/). Symlinks are resolved and the real
  path must still be inside the same root. Anything else is refused before any work starts.
- Every HomeData access goes through the volume UUID guard (files.homedata.HomeData.check) and
  `homedata_io.run_sync` (own thread, hard timeout, at most 4 outstanding). A stuck or missing
  drive becomes DriveUnavailable ("drive not responding"); nothing falls back to the internal disk.
- The audio is copied to a staging dir on the internal disk first, so ffmpeg and MLX only read
  internal files (they never become new TCC subjects on HomeData; FP 3.5).
- Outputs are written as `.<name>.tmp-<pid>` + fsync + rename, in this order:
  `<stem>.transcript.json`, `<stem>.txt`, then the `<stem>.done` marker last. A failure writes
  `<stem>.error.json` instead. A caller treats only `.done` (or `.error.json`) as final.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from agent_harbor import homedata_io
from agent_harbor.files.homedata import DriveUnavailable, HomeData, copy_timeout
from agent_harbor.transcribe.settings import TranscribeConfig

__all__ = ["DriveUnavailable", "PathRefused", "Storage", "marker_paths"]


class PathRefused(ValueError):
    """The path is outside every allowed root, not absolute, or not a plain file/dir."""


def marker_paths(out_dir: Path, stem: str) -> dict[str, Path]:
    return {
        "json": out_dir / f"{stem}.transcript.json",
        "txt": out_dir / f"{stem}.txt",
        "done": out_dir / f"{stem}.done",
        "error": out_dir / f"{stem}.error.json",
    }


def _under(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


class Storage:
    def __init__(self, cfg: TranscribeConfig, homedata: HomeData | None = None):
        self.cfg = cfg
        self.homedata = homedata or HomeData(
            cfg.homedata_mount, cfg.homedata_uuid, timeout_s=cfg.homedata_timeout_s
        )

    # ---- policy ------------------------------------------------------------------------------

    def on_homedata(self, p: Path) -> bool:
        return _under(os.path.normpath(str(p)), str(self.cfg.homedata_mount))

    def root_of(self, p: Path | str) -> Path:
        """The allowed root `p` lies in (lexically). Raises PathRefused. Touches no disk."""
        s = str(p)
        if not os.path.isabs(s) or ".." in Path(s).parts or "\x00" in s:
            raise PathRefused(f"refusing path {s!r}: must be absolute without '..'")
        n = os.path.normpath(s)
        for root in self.cfg.allowed_roots:
            if _under(n, os.path.normpath(str(root))):
                return root
        raise PathRefused(f"refusing path {s!r}: outside the allowed roots")

    def _real_check(self, p: Path, root: Path) -> Path:
        """Runs where the path lives (HomeData: in a homedata_io thread). Symlinks may not escape."""
        real_root = os.path.realpath(root)
        real = os.path.realpath(p)
        if not _under(real, real_root):
            raise PathRefused(f"refusing path {str(p)!r}: it resolves outside {root}")
        return Path(real)

    def _hd(self, fn, *args, timeout: float | None = None):
        """Guard, then fn in a homedata_io thread with a hard limit."""
        self.homedata.check()
        try:
            return homedata_io.run_sync(fn, *args, timeout=timeout or self.cfg.homedata_timeout_s)
        except homedata_io.DriveNotResponding as e:
            self.homedata._fail(str(e))
            raise DriveUnavailable(str(e)) from e

    def _do(self, p: Path, fn, *args, timeout: float | None = None):
        return self._hd(fn, *args, timeout=timeout) if self.on_homedata(p) else fn(*args)

    # ---- input -------------------------------------------------------------------------------

    def stage_in(self, audio: Path, dest_dir: Path) -> Path:
        """Copy the audio to the internal staging dir; returns the staging path."""
        root = self.root_of(audio)

        def stat() -> int:
            real = self._real_check(audio, root)
            if not real.is_file():
                raise PathRefused(f"{audio} is not a file")
            return real.stat().st_size

        size = self._do(audio, stat)
        if size > self.cfg.max_input_bytes:
            raise PathRefused(f"{audio.name} is {size} bytes, over the {self.cfg.max_input_bytes} limit")
        if size == 0:
            raise PathRefused(f"{audio.name} is empty")
        dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        dest = dest_dir / ("input" + "".join(audio.suffixes[-1:]).lower()[:10])

        def copy() -> None:
            shutil.copyfile(self._real_check(audio, root), dest)

        self._do(audio, copy, timeout=copy_timeout(size))
        return dest

    # ---- output ------------------------------------------------------------------------------

    def check_out_dir(self, out_dir: Path) -> None:
        """Out dir must be allowed; it is created if missing (inside its root)."""
        root = self.root_of(out_dir)

        def mk() -> None:
            out_dir.mkdir(parents=True, exist_ok=True)
            self._real_check(out_dir, root)

        self._do(out_dir, mk)

    def exists(self, p: Path) -> bool:
        return bool(self._do(p, p.exists))

    @staticmethod
    def _atomic_write(p: Path, data: bytes) -> None:
        tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)

    def write(self, p: Path, data: bytes) -> None:
        self._do(p, self._atomic_write, p, data, timeout=copy_timeout(len(data)))

    def unlink(self, p: Path) -> None:
        self._do(p, lambda: p.unlink(missing_ok=True))

    def write_result(
        self, out_dir: Path, stem: str, transcript: dict, text: str, done: dict
    ) -> dict[str, str]:
        m = marker_paths(out_dir, stem)
        self.unlink(m["error"])  # a retry that succeeds clears an earlier failure
        self.write(m["json"], json.dumps(transcript, ensure_ascii=False, indent=1).encode())
        self.write(m["txt"], text.encode())
        self.write(m["done"], json.dumps(done, ensure_ascii=False).encode())  # last: the result is final
        return {k: str(v) for k, v in m.items() if k != "error"}

    def write_error(self, out_dir: Path, stem: str, error: dict) -> str:
        m = marker_paths(out_dir, stem)
        self.write(m["error"], json.dumps(error, ensure_ascii=False, indent=1).encode())
        return str(m["error"])
