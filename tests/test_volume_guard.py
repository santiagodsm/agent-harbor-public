from __future__ import annotations

import plistlib
import subprocess
import sys

import pytest

from agent_harbor import volume_guard
from agent_harbor.volume_guard import VolumeUnavailable, require_volume

UUID = "00000000-1111-4222-8333-444444444444"


def fake_diskutil(uuid: str, rc: int = 0):
    def run(cmd, capture_output, check, timeout=None):
        assert timeout  # WP1: diskutil is always time-limited
        class P:
            returncode = rc
            stdout = plistlib.dumps({"VolumeUUID": uuid, "MountPoint": "/Volumes/X"}) if rc == 0 else b""
            stderr = b"" if rc == 0 else b"Could not find disk"
        return P()

    return run


def test_match_returns_path(tmp_path, monkeypatch):
    monkeypatch.setattr(volume_guard.subprocess, "run", fake_diskutil(UUID))
    assert require_volume(tmp_path, UUID.lower()) == tmp_path


def test_mismatch_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(volume_guard.subprocess, "run", fake_diskutil("DEADBEEF-0000-0000-0000-000000000000"))
    with pytest.raises(VolumeUnavailable, match="expected"):
        require_volume(tmp_path, UUID)


def test_diskutil_failure_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(volume_guard.subprocess, "run", fake_diskutil("", rc=1))
    with pytest.raises(VolumeUnavailable):
        require_volume(tmp_path, UUID)


def test_missing_path_raises_without_creating(tmp_path):
    target = tmp_path / "Volumes" / "HomeData"
    with pytest.raises(VolumeUnavailable):
        require_volume(target, UUID)
    assert not target.exists()


@pytest.mark.live
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_live_root_volume_uuid():
    actual = plistlib.loads(
        subprocess.run(["/usr/sbin/diskutil", "info", "-plist", "/"], capture_output=True, check=True).stdout
    )["VolumeUUID"]
    assert require_volume("/", actual).as_posix() == "/"
    with pytest.raises(VolumeUnavailable):
        require_volume("/", "00000000-0000-0000-0000-000000000000")


def test_diskutil_timeout_raises(tmp_path, monkeypatch):
    def hang(cmd, capture_output, check, timeout=None):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(volume_guard.subprocess, "run", hang)
    with pytest.raises(VolumeUnavailable, match="did not answer"):
        require_volume(tmp_path, UUID)
