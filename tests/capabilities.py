"""What this test process may do. In a restricted environment (no loopback, no disk images, e.g. a
container or a sandboxed CI runner) some tests cannot work; they skip with a reason instead of
failing. On a normal Mac every probe succeeds and nothing skips. (The review worker's own
`sandbox-exec` test run was removed on 2026-10-26.)"""

from __future__ import annotations

import functools
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

UNAVAILABLE = "not possible in this environment"


def _ok(argv: list[str], timeout: int = 60) -> bool:
    try:
        return subprocess.run(argv, capture_output=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@functools.cache
def can_make_disk_images() -> bool:
    if not Path("/usr/bin/hdiutil").exists():
        return False
    with tempfile.TemporaryDirectory() as d:
        return _ok(
            [
                "/usr/bin/hdiutil",
                "create",
                "-quiet",
                "-size",
                "1m",
                "-fs",
                "HFS+",
                "-volname",
                "cap",
                str(Path(d) / "cap.dmg"),
            ]
        )


@functools.cache
def can_query_disks() -> bool:
    return Path("/usr/sbin/diskutil").exists() and _ok(["/usr/sbin/diskutil", "info", "-plist", "/"])


@functools.cache
def can_use_loopback() -> bool:
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            with socket.create_connection(s.getsockname(), timeout=5):
                return True
    except OSError:
        return False


def needs(ok: bool, what: str):
    return pytest.mark.skipif(not ok, reason=f"{what}: {UNAVAILABLE}")
