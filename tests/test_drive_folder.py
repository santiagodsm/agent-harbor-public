"""W4 (backlog 8c): Drive for desktop folder reader. Uses a fake account folder in tmp; never
touches ~/Library/CloudStorage (only the `live` test does, in the supervised setup session)."""

from __future__ import annotations

import os
import sys
import time

import pytest

from agent_harbor.connectors import _subproc, drive_folder
from agent_harbor.connectors.drive_folder import (
    DriveFolder,
    DriveHealth,
    DriveNotFound,
    DrivePathRefused,
    DriveUnavailable,
    account_root,
)


@pytest.fixture
def drive(tmp_path):
    root = account_root("me@example.com", tmp_path / "CloudStorage")
    (root / "My Drive" / "Docs").mkdir(parents=True)
    (root / "My Drive" / "Docs" / "a.txt").write_bytes(b"hello")
    (root / "My Drive" / "top.pdf").write_bytes(b"%PDF")
    return DriveFolder(root)


def test_list_and_read(drive):
    names = [(e.name, e.is_dir) for e in drive.list_dir("My Drive")]
    assert names == [("Docs", True), ("top.pdf", False)]
    assert [e.name for e in drive.list_dir("")] == ["My Drive"]
    assert drive.read_bytes("My Drive/Docs/a.txt") == b"hello"
    with pytest.raises(DriveNotFound):
        drive.read_bytes("My Drive/none.txt")
    with pytest.raises(DrivePathRefused):
        drive.read_bytes("My Drive/Docs/a.txt", max_bytes=3)


def test_copy_to_outside_destination_only(drive, tmp_path):
    dest = tmp_path / "spool" / "a.txt"
    dest.parent.mkdir()
    assert drive.copy_to("My Drive/Docs/a.txt", dest) == 5
    assert dest.read_bytes() == b"hello"
    with pytest.raises(DrivePathRefused, match="already exists"):  # never overwrites
        drive.copy_to("My Drive/Docs/a.txt", dest)
    with pytest.raises(DrivePathRefused):
        drive.copy_to("My Drive/Docs/a.txt", drive.root / "My Drive" / "copy.txt")


@pytest.mark.parametrize(
    "rel",
    ["../x", "My Drive/../../etc/passwd", "/etc/passwd", "My Drive//x", "My Drive/./x"],
)
def test_bad_paths_refused_before_any_child(drive, rel, monkeypatch):
    monkeypatch.setattr(drive_folder, "run_child", lambda *a, **k: pytest.fail("child started"))
    with pytest.raises(DrivePathRefused):
        drive.read_bytes(rel)


def test_writes_anywhere_in_my_drive_and_shared_drives(drive):
    """Task 0063: the whole Drive, no Shelly folder. New files and folders go anywhere inside
    My Drive or a shared drive; never at the account root, My Drive or a shared drive itself."""
    (drive.root / "Shared drives" / "Team").mkdir(parents=True)
    assert drive.write_bytes("My Drive/note.md", b"v1") is None
    drive.write_bytes("My Drive/New folder/deep/x.txt", b"x")  # missing folders are created
    drive.write_bytes("Shared drives/Team/plan.txt", b"p")
    assert (drive.root / "My Drive" / "note.md").read_bytes() == b"v1"
    assert (drive.root / "My Drive" / "New folder" / "deep" / "x.txt").read_bytes() == b"x"
    assert (drive.root / "Shared drives" / "Team" / "plan.txt").read_bytes() == b"p"
    assert not [p for p in (drive.root / "My Drive").iterdir() if "harbor-tmp" in p.name]
    for rel in ["My Drive", "top.txt", "Shared drives/x.txt", "Shared drives", "Other computers/a/b"]:
        with pytest.raises(DrivePathRefused):
            drive.write_bytes(rel, b"no")
    with pytest.raises(DrivePathRefused):
        drive.write_bytes("My Drive/Docs", b"no")  # will not replace a folder


def test_overwrite_needs_replace_and_keeps_the_old_version(drive, monkeypatch):
    with pytest.raises(DrivePathRefused, match="exists"):
        drive.write_bytes("My Drive/Docs/a.txt", b"new")
    assert (drive.root / "My Drive" / "Docs" / "a.txt").read_bytes() == b"hello"
    monkeypatch.setattr(drive_folder.time, "strftime", lambda *a: "2026-10-28 143200")
    kept = drive.write_bytes("My Drive/Docs/a.txt", b"new", replace=True)
    assert kept == "My Drive/Docs/a (previous 2026-10-28 143200).txt"
    assert (drive.root / kept).read_bytes() == b"hello"
    assert (drive.root / "My Drive" / "Docs" / "a.txt").read_bytes() == b"new"
    # same second again: a free name, never over the first copy
    kept2 = drive.write_bytes("My Drive/Docs/a.txt", b"newer", replace=True)
    assert kept2 == "My Drive/Docs/a (previous 2026-10-28 143200 2).txt"
    assert (drive.root / kept).read_bytes() == b"hello" and (drive.root / kept2).read_bytes() == b"new"


@pytest.mark.parametrize(
    "suffix", [".gdoc", ".gsheet", ".gslides", ".gdraw", ".gform", ".gmap", ".gsite", ".GJAM"]
)
def test_google_pointer_files_are_never_replaced_deleted_or_moved(drive, suffix, monkeypatch):
    f = drive.root / "My Drive" / f"Budget{suffix}"
    f.write_bytes(b'{"doc_id": "x"}')
    with pytest.raises(DrivePathRefused, match="pointer"):
        drive.write_bytes(f"My Drive/Budget{suffix}", b"x", replace=True)
    with pytest.raises(DrivePathRefused, match="pointer"):
        drive.delete(f"My Drive/Budget{suffix}")
    with pytest.raises(DrivePathRefused, match="pointer"):
        drive.move(f"My Drive/Budget{suffix}", f"My Drive/Docs/Budget{suffix}")
    assert f.read_bytes() == b'{"doc_id": "x"}'
    # the child refuses too (a caller that skipped the parent checks)
    monkeypatch.setattr(drive_folder, "_refuse_pointer", lambda name: None)
    with pytest.raises(DrivePathRefused, match="pointer"):
        drive.write_bytes(f"My Drive/Budget{suffix}", b"x", replace=True)
    assert f.read_bytes() == b'{"doc_id": "x"}'


def test_replace_copies_under_a_hidden_name_first_and_sweeps_old_leftovers(drive, monkeypatch):
    docs = drive.root / "My Drive" / "Docs"
    stale = docs / ".a.txt.harbor-tmp-prev-999"
    stale.write_bytes(b"half")
    fresh = docs / ".b.txt.harbor-tmp-123"
    fresh.write_bytes(b"in use")
    mine = docs / ".hidden-but-not-ours"
    mine.write_bytes(b"keep")
    old = time.time() - 2 * 3600
    os.utime(stale, (old, old))
    os.utime(mine, (old, old))
    kept = drive.write_bytes("My Drive/Docs/a.txt", b"new", replace=True)
    names = sorted(p.name for p in docs.iterdir())
    assert not stale.exists() and fresh.exists() and mine.exists()  # only our old leftovers go
    assert [n for n in names if "harbor-tmp" in n] == [fresh.name]
    assert (drive.root / kept).read_bytes() == b"hello"
    # a copy that fails half way never shows up under the visible "(previous ...)" name
    real_open = drive_folder.os.open

    def fail_on_prev(path, *a, **k):
        if "harbor-tmp-prev" in str(path):
            raise OSError(28, "No space left on device")
        return real_open(path, *a, **k)

    monkeypatch.setattr(drive_folder.os, "open", fail_on_prev)
    with pytest.raises(OSError):
        drive_folder._write(
            {"root": str(drive.root), "rel": "My Drive/Docs/a.txt", "data": "eA==", "replace": True,
             "stamp": "2030-01-01 000000"}
        )
    assert not [p for p in docs.iterdir() if "2030-01-01" in p.name]
    assert (docs / "a.txt").read_bytes() == b"new"  # untouched


def test_mkdir_delete_and_move(drive):
    assert drive.mkdir("My Drive/Projects/2026") is True
    assert drive.mkdir("My Drive/Projects/2026") is False  # already there
    with pytest.raises(DrivePathRefused):
        drive.mkdir("My Drive/top.pdf/x")  # under a file
    drive.move("My Drive/top.pdf", "My Drive/Projects/2026/top.pdf")
    assert (drive.root / "My Drive" / "Projects" / "2026" / "top.pdf").read_bytes() == b"%PDF"
    with pytest.raises(DrivePathRefused, match="destination exists"):
        drive.move("My Drive/Docs/a.txt", "My Drive/Projects/2026/top.pdf")
    with pytest.raises(DrivePathRefused, match="into itself"):
        drive.move("My Drive/Projects", "My Drive/Projects/2026/inner")
    with pytest.raises(DrivePathRefused, match="not empty"):
        drive.delete("My Drive/Projects/2026")
    drive.delete("My Drive/Projects/2026/top.pdf")
    drive.delete("My Drive/Projects/2026")
    assert not (drive.root / "My Drive" / "Projects" / "2026").exists()
    with pytest.raises(DriveNotFound):
        drive.delete("My Drive/none.txt")
    for rel in ["My Drive", "", "Shared drives/Team"]:
        with pytest.raises(DrivePathRefused):
            drive.delete(rel)
    with pytest.raises(DrivePathRefused):
        drive.move("My Drive/Docs", "Docs")  # out of My Drive


def test_symlinks_cannot_lead_outside(drive, tmp_path):
    secret = tmp_path / "outside"
    secret.mkdir()
    (secret / "s.txt").write_bytes(b"secret")
    (drive.root / "My Drive" / "link").symlink_to(secret)
    with pytest.raises(DrivePathRefused):
        drive.read_bytes("My Drive/link/s.txt")
    with pytest.raises(DrivePathRefused):
        drive.write_bytes("My Drive/link/new.txt", b"x")
    with pytest.raises(DrivePathRefused):
        drive.mkdir("My Drive/link/new")
    with pytest.raises(DrivePathRefused):
        drive.move("My Drive/Docs/a.txt", "My Drive/link/a.txt")
    (drive.root / "My Drive" / "f.txt").symlink_to(secret / "s.txt")
    with pytest.raises(DrivePathRefused):
        drive.write_bytes("My Drive/f.txt", b"x", replace=True)
    with pytest.raises(DrivePathRefused):
        drive.delete("My Drive/f.txt")
    # a link inside My Drive pointing at the account root cannot reach the root either
    (drive.root / "My Drive" / "up").symlink_to(drive.root)
    with pytest.raises(DrivePathRefused):
        drive.write_bytes("My Drive/up/root.txt", b"x")
    assert sorted(p.name for p in secret.iterdir()) == ["s.txt"]
    assert (secret / "s.txt").read_bytes() == b"secret"
    assert not (drive.root / "root.txt").exists()


def test_timeouts_are_10s_list_and_60s_read_write(drive, monkeypatch):
    seen = []
    real = drive_folder.run_child

    def spy(module, request, timeout):
        seen.append((request["op"], timeout))
        return real(module, request, timeout)

    monkeypatch.setattr(drive_folder, "run_child", spy)
    drive.list_dir()
    drive.read_bytes("My Drive/top.pdf")
    drive.write_bytes("My Drive/t.txt", b"t")
    drive.mkdir("My Drive/m")
    drive.move("My Drive/t.txt", "My Drive/m/t.txt")
    drive.delete("My Drive/m/t.txt")
    assert seen == [
        ("list", 10.0), ("read", 60.0), ("write", 60.0), ("mkdir", 60.0), ("move", 60.0), ("delete", 60.0)
    ]


def test_hang_becomes_unavailable_now(drive, tmp_path, monkeypatch):
    hang = tmp_path / "hang.sh"
    hang.write_text("#!/bin/sh\nexec sleep 30\n")
    hang.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(hang))
    t0 = time.monotonic()
    with pytest.raises(DriveUnavailable, match="unavailable now"):
        drive.list_dir(timeout=0.5)
    assert time.monotonic() - t0 < 5
    deadline = time.monotonic() + 5
    while _subproc.inflight() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _subproc.inflight() == 0


def test_missing_drive_folder_is_unavailable(tmp_path):
    with pytest.raises(DriveUnavailable):
        DriveFolder(tmp_path / "GoogleDrive-x").list_dir()


def test_incident_only_after_2h_unreachable():
    h = DriveHealth()
    assert h.failure(now=1000) is False
    assert h.failure(now=1000 + 7199) is False
    assert h.failure(now=1000 + 7200) is True
    h.success()
    assert h.failure(now=20000) is False


@pytest.mark.live
@pytest.mark.parametrize("account", ["owner@example.com", "owner@work.example"])
def test_live_list_my_drive(account):
    """Setup session only (PERSONAL_AGENT 6.7 step 8), from a worker task, after Drive for desktop
    is installed and signed in to both accounts (personal and work, task 0063)."""
    folder = DriveFolder(account_root(account))
    assert folder.list_dir("My Drive") is not None
