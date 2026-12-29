"""Fail-closed check that an external volume is really mounted where we expect it.

The architecture forbids silently writing into a freshly created empty directory on the
system disk when the external volume is absent. A path check alone cannot tell the two
apart, so we compare the mounted volume's UUID (via `diskutil info -plist`) with the one
recorded in configuration. This module never creates directories.
"""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path


class VolumeUnavailable(RuntimeError):
    """The expected volume is not mounted at the path, or a different volume is."""


def _diskutil_info(path: Path, timeout: float = 15.0) -> dict:
    try:
        proc = subprocess.run(
            ["/usr/sbin/diskutil", "info", "-plist", str(path)],
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise VolumeUnavailable(f"diskutil did not answer for {path} within {timeout:g} s") from exc
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode(errors="replace").strip()
        raise VolumeUnavailable(f"diskutil could not describe {path}: {err}")
    try:
        return plistlib.loads(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        raise VolumeUnavailable(f"unreadable diskutil output for {path}: {exc}") from exc


def require_volume(path: str | Path, expected_uuid: str) -> Path:
    """Return `path` if the volume mounted there has `expected_uuid`; raise otherwise.

    Also raises if `path` does not exist or is not a directory. Case-insensitive UUID match.
    BLOCKING (stat + diskutil): from the coordinator, call it through `homedata_io`.
    """
    p = Path(path)
    if not p.is_dir():
        raise VolumeUnavailable(f"{p} is not a mounted directory")
    info = _diskutil_info(p)
    actual = str(info.get("VolumeUUID", "")).strip()
    mount_point = str(info.get("MountPoint", "")).strip()
    if not actual:
        raise VolumeUnavailable(f"no VolumeUUID reported for {p}")
    if actual.lower() != expected_uuid.strip().lower():
        raise VolumeUnavailable(
            f"volume at {p} has UUID {actual}, expected {expected_uuid} (mount point {mount_point})"
        )
    return p
