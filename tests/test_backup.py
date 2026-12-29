"""Backup, serve, pull and restore: a full round trip with real sqlite3 and openssl (WP1: plain
encrypted files, nothing mounted; legacy .dmg handling keeps its retry test)."""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import BACKUP, GATEWAY, PY


def make_db(path: Path, table: str, rows: int):
    con = sqlite3.connect(str(path))
    con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany(f"INSERT INTO {table} (v) VALUES (?)", [(f"r{i}",) for i in range(rows)])
    con.commit()
    con.close()


@pytest.fixture
def world(tmp_path):
    data = tmp_path / "data"
    config = tmp_path / "config"
    staging = tmp_path / "staging"
    extra = tmp_path / "context"
    for d in (data, config, staging, extra):
        d.mkdir()
    make_db(data / "agent.sqlite", "task", 5)
    make_db(data / "gateway.sqlite", "push_audit", 3)
    (config / "coordinator.toml").write_text('name = "x"\n')
    (config / "secrets.env").write_text("TELEGRAM_BOT_TOKEN=not-a-real-value\n")
    (config / "other.env").write_text("X=1\n")
    (extra / "CONTEXT.md").write_text("ctx\n")
    pw = tmp_path / "pass"
    pw.write_bytes(b"unit-test-passphrase-42")
    pw.chmod(0o600)
    return dict(data=data, config=config, staging=staging, extra=extra, pw=pw, tmp=tmp_path)


def run_backup(w, now, retention=14):
    return subprocess.run(
        [PY, str(BACKUP / "harbor-backup"), "--data-dir", str(w["data"]), "--config-dir",
         str(w["config"]), "--staging", str(w["staging"]), "--passphrase-file", str(w["pw"]),
         "--extra", str(w["extra"]), "--retention", str(retention), "--now", now],
        capture_output=True, text=True, timeout=300,
    )


def test_backup_then_restore_round_trip(world):
    r = run_backup(world, "20260101-0300")
    assert r.returncode == 0, r.stderr
    image = world["staging"] / "agent-harbor-20260101-0300.tgz.enc"
    sidecar = world["staging"] / "agent-harbor-20260101-0300.sha256"
    assert image.exists() and sidecar.exists()
    assert sidecar.read_text().split()[0] == hashlib.sha256(image.read_bytes()).hexdigest()
    assert "skip (secret): secrets.env" in r.stderr

    out = world["tmp"] / "restored"
    rr = subprocess.run(
        [PY, str(BACKUP / "harbor-restore"), str(image), "--passphrase-file", str(world["pw"]),
         "--out", str(out)],
        capture_output=True, text=True, timeout=300,
    )
    assert rr.returncode == 0, rr.stdout + rr.stderr
    assert "RESULT: PASS" in rr.stdout
    assert "integrity_check = ok" in rr.stdout
    assert "task" in rr.stdout and "5 rows" in rr.stdout
    assert "push_audit" in rr.stdout and "3 rows" in rr.stdout
    assert (out / "config" / "coordinator.toml").exists()
    assert not (out / "config" / "secrets.env").exists()
    assert not (out / "config" / "other.env").exists()
    assert (out / "extra" / "context" / "CONTEXT.md").read_text() == "ctx\n"
    manifest = (out / "MANIFEST.txt").read_text()
    assert "secrets.env" not in manifest and ".env" not in manifest
    rowcounts = (out / "ROWCOUNTS.txt").read_text().splitlines()
    assert rowcounts == ["data/agent.sqlite\ttask\t5", "data/gateway.sqlite\tpush_audit\t3"]
    assert any(line.endswith("  ROWCOUNTS.txt") for line in manifest.splitlines())


def test_restore_rejects_wrong_passphrase(world):
    assert run_backup(world, "20260102-0300").returncode == 0
    bad = world["tmp"] / "bad"
    bad.write_bytes(b"wrong")
    bad.chmod(0o600)
    rr = subprocess.run(
        [PY, str(BACKUP / "harbor-restore"), str(world["staging"] / "agent-harbor-20260102-0300.tgz.enc"),
         "--passphrase-file", str(bad), "--out", str(world["tmp"] / "o")],
        capture_output=True, text=True, timeout=300,
    )
    assert rr.returncode != 0


def test_passphrase_file_must_be_private(world):
    world["pw"].chmod(0o644)
    r = run_backup(world, "20260103-0300")
    assert r.returncode != 0 and "chmod 600" in r.stderr


def test_retention_prunes_oldest(world):
    for stamp in ("20260101-0300", "20260102-0300", "20260103-0300"):
        assert run_backup(world, stamp, retention=2).returncode == 0
    names = sorted(p.name for p in world["staging"].iterdir() if not p.name.startswith("harbor-backup-"))
    assert names == [
        "agent-harbor-20260102-0300.sha256", "agent-harbor-20260102-0300.tgz.enc",
        "agent-harbor-20260103-0300.sha256", "agent-harbor-20260103-0300.tgz.enc",
    ]


def serve(world, command):
    env = dict(os.environ, HARBOR_BACKUP_STAGING=str(world["staging"]), SSH_ORIGINAL_COMMAND=command)
    return subprocess.run(
        [PY, str(GATEWAY / "harbor-backup-serve")], env=env, capture_output=True, timeout=60
    )


def test_backup_serve_list_get_and_deny(world):
    r = run_backup(world, "20260104-0300")
    assert r.returncode == 0, r.stderr
    listing = serve(world, "list")
    assert listing.returncode == 0
    lines = listing.stdout.decode().splitlines()
    assert len(lines) == 2 and lines[0].startswith("agent-harbor-20260104-0300.sha256\t")
    assert lines[1].startswith("agent-harbor-20260104-0300.tgz.enc\t")
    got = serve(world, "get agent-harbor-20260104-0300.sha256")
    assert got.returncode == 0
    assert got.stdout == (world["staging"] / "agent-harbor-20260104-0300.sha256").read_bytes()
    for bad in ("get ../pass", "get agent-harbor-20260104-0300.tgz.enc; ls", "ls", "", "get nope.dmg"):
        r = serve(world, bad)
        assert r.returncode == 1, bad
        assert b"denied" in r.stderr


@pytest.fixture
def fake_ssh_serve(world):
    script = world["tmp"] / "fake-ssh"
    script.write_text(
        "#!/bin/sh\nshift\n"
        f'export SSH_ORIGINAL_COMMAND="$*" HARBOR_BACKUP_STAGING="{world["staging"]}"\n'
        f'exec {PY} "{GATEWAY / "harbor-backup-serve"}"\n'
    )
    script.chmod(0o700)
    return script


def run_pull(world, fake, dest, retention=30, state=None):
    env = dict(os.environ, HARBOR_SSH_CMD=str(fake))
    state = state or world["tmp"] / "state" / "backup-pull.json"
    return subprocess.run(
        [PY, str(BACKUP / "harbor-backup-pull"), "--target", "harbor@fake", "--identity", "/dev/null",
         "--dest", str(dest), "--state", str(state), "--retention", str(retention)],
        env=env, capture_output=True, text=True, timeout=300,
    )


def test_pull_downloads_verifies_and_is_idempotent(world, fake_ssh_serve):
    assert run_backup(world, "20260105-0300").returncode == 0
    dest = world["tmp"] / "icloud"
    r = run_pull(world, fake_ssh_serve, dest)
    assert r.returncode == 0, r.stderr
    assert "2 downloaded" in r.stderr  # the image and its sidecar
    assert (dest / "agent-harbor-20260105-0300.tgz.enc").exists()
    assert (dest / "agent-harbor-20260105-0300.sha256").exists()
    r2 = run_pull(world, fake_ssh_serve, dest)
    assert r2.returncode == 0 and "0 downloaded" in r2.stderr
    # pulled image restores
    rr = subprocess.run(
        [PY, str(BACKUP / "harbor-restore"), str(dest / "agent-harbor-20260105-0300.tgz.enc"),
         "--passphrase-file", str(world["pw"]), "--out", str(world["tmp"] / "from-icloud")],
        capture_output=True, text=True, timeout=300,
    )
    assert rr.returncode == 0 and "RESULT: PASS" in rr.stdout


def test_pull_rejects_corrupted_transfer(world):
    assert run_backup(world, "20260106-0300").returncode == 0
    corrupt = world["tmp"] / "corrupt-ssh"
    corrupt.write_text(
        "#!/bin/sh\nshift\n"
        f'export SSH_ORIGINAL_COMMAND="$*" HARBOR_BACKUP_STAGING="{world["staging"]}"\n'
        'case "$*" in get*) printf garbage; exit 0;; esac\n'
        f'exec {PY} "{GATEWAY / "harbor-backup-serve"}"\n'
    )
    corrupt.chmod(0o700)
    dest = world["tmp"] / "icloud2"
    r = run_pull(world, corrupt, dest)
    assert r.returncode == 1
    assert "sha256 mismatch" in r.stderr
    assert not any(dest.iterdir())


def test_pull_when_mini_unreachable_exits_quietly(world):
    down = world["tmp"] / "down-ssh"
    down.write_text("#!/bin/sh\nexit 255\n")
    down.chmod(0o700)
    r = run_pull(world, down, world["tmp"] / "icloud3")
    assert r.returncode == 0 and "unreachable" in r.stderr


def make_live_wal_db(path: Path, table: str, rows: int):
    """Like the gateway hooks: WAL mode, and the -wal/-shm companions still present."""
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany(f"INSERT INTO {table} (v) VALUES (?)", [(f"r{i}",) for i in range(rows)])
    con.commit()
    return con  # keep open so -wal/-shm stay on disk during the backup


def test_backup_and_restore_of_live_wal_database(world):
    """Regression: the first real run on the mini failed with 'unable to open database file (14)'
    because the .backup copy of a WAL database could not be opened with -readonly."""
    (world["data"] / "gateway.sqlite").unlink()
    con = make_live_wal_db(world["data"] / "gateway.sqlite", "push_audit", 4)
    try:
        assert (world["data"] / "gateway.sqlite-wal").exists()
        assert (world["data"] / "gateway.sqlite-shm").exists()
        r = run_backup(world, "20260102-0300")
        assert r.returncode == 0, r.stderr
        assert "gateway.sqlite (integrity ok)" in r.stderr + r.stdout
    finally:
        con.close()
    image = world["staging"] / "agent-harbor-20260102-0300.tgz.enc"
    out = world["tmp"] / "restored-wal"
    rr = subprocess.run(
        [PY, str(BACKUP / "harbor-restore"), str(image), "--passphrase-file", str(world["pw"]),
         "--out", str(out)],
        capture_output=True, text=True, timeout=300,
    )
    assert rr.returncode == 0, rr.stdout + rr.stderr
    assert "RESULT: PASS" in rr.stdout and "integrity_check = ok" in rr.stdout
    restored = next(out.rglob("gateway.sqlite"))
    assert restored.read_bytes()[18:20] == b"\x01\x01"  # rollback journal, self-contained
    assert not list(out.rglob("*.sqlite-wal")) and not list(out.rglob("*.sqlite-shm"))
    assert "push_audit" in rr.stdout and "4 rows" in rr.stdout


def test_pull_with_unwritable_dest_fails_with_one_clear_line(world, tmp_path):
    dest = tmp_path / "locked"
    dest.mkdir()
    dest.chmod(0o500)
    try:
        down = world["tmp"] / "never-called-ssh"
        down.write_text("#!/bin/sh\necho called >&2\nexit 255\n")
        down.chmod(0o700)
        r = run_pull(world, down, dest)
    finally:
        dest.chmod(0o700)
    assert r.returncode == 1
    assert "cannot write to" in r.stderr and "Traceback" not in r.stderr
    assert "called" not in r.stderr


def test_pull_when_dest_cannot_be_listed_still_succeeds(world, fake_ssh_serve):
    # Mirrors macOS TCC on iCloud Drive for a LaunchAgent at the OS level: the folder may be
    # written and its known files stat'ed, but not listed (mode 0300). The pull never lists it.
    assert run_backup(world, "20260107-0300").returncode == 0
    dest = world["tmp"] / "icloud4"
    dest.mkdir()
    dest.chmod(0o300)
    try:
        r = run_pull(world, fake_ssh_serve, dest)
        r2 = run_pull(world, fake_ssh_serve, dest)
    finally:
        dest.chmod(0o700)
    assert r.returncode == 0, r.stderr
    assert "2 downloaded" in r.stderr and "Traceback" not in r.stderr
    assert r2.returncode == 0 and "0 downloaded" in r2.stderr, r2.stderr
    assert (dest / "agent-harbor-20260107-0300.tgz.enc").exists()


# --- in-process pull with os.listdir / os.scandir forbidden ------------------------------------

def load_pull_module():
    loader = importlib.machinery.SourceFileLoader("harbor_backup_pull", str(BACKUP / "harbor-backup-pull"))
    spec = importlib.util.spec_from_loader("harbor_backup_pull", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture
def unlistable(monkeypatch):
    """Make listing any directory under `dest` raise PermissionError, like TCC under launchd."""
    roots = []
    real_listdir, real_scandir = os.listdir, os.scandir

    def guarded(real):
        def fn(path="."):
            p = os.path.realpath(os.fspath(path))
            if any(p == r or p.startswith(r + os.sep) for r in roots):
                raise PermissionError(1, "Operation not permitted", os.fspath(path))
            return real(path)
        return fn

    monkeypatch.setattr(os, "listdir", guarded(real_listdir))
    monkeypatch.setattr(os, "scandir", guarded(real_scandir))
    return lambda d: roots.append(os.path.realpath(str(d)))


def pull_inproc(monkeypatch, capsys, fake, dest, state, retention=30):
    mod = load_pull_module()
    monkeypatch.setenv("HARBOR_SSH_CMD", str(fake))
    monkeypatch.setattr(sys, "argv", [
        "harbor-backup-pull", "--target", "harbor@fake", "--identity", "/dev/null",
        "--dest", str(dest), "--state", str(state), "--retention", str(retention),
    ])
    rc = mod.main()
    return rc, capsys.readouterr().err


def state_files(state):
    return json.loads(Path(state).read_text())["files"]


def test_pull_unlistable_dest_downloads_writes_state_and_is_idempotent(
        world, fake_ssh_serve, unlistable, monkeypatch, capsys):
    assert run_backup(world, "20260108-0300").returncode == 0
    dest = world["tmp"] / "icloud5"
    dest.mkdir()
    unlistable(dest)
    with pytest.raises(PermissionError):
        os.listdir(dest)
    state = world["tmp"] / "st" / "backup-pull.json"
    rc, err = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state)
    assert rc == 0, err
    assert "2 downloaded" in err and "Traceback" not in err
    files = state_files(state)
    assert sorted(files) == ["agent-harbor-20260108-0300.sha256", "agent-harbor-20260108-0300.tgz.enc"]
    img = dest / "agent-harbor-20260108-0300.tgz.enc"
    entry = files[img.name]
    assert entry["sha256"] == hashlib.sha256(img.read_bytes()).hexdigest()
    assert entry["size"] == img.stat().st_size and entry["downloaded_at"] and entry["status"] == "ok"
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert stat.S_IMODE(state.parent.stat().st_mode) == 0o700
    assert not (dest / (img.name + ".part")).exists()

    rc2, err2 = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state)
    assert rc2 == 0 and "0 downloaded" in err2, err2
    assert state_files(state) == files


def test_pull_seeds_state_from_existing_copies_without_listing(
        world, fake_ssh_serve, unlistable, monkeypatch, capsys):
    assert run_backup(world, "20260109-0300").returncode == 0
    dest = world["tmp"] / "icloud6"
    dest.mkdir()
    for f in world["staging"].iterdir():  # copies already in iCloud from an earlier version
        shutil.copy2(f, dest / f.name)
    unlistable(dest)
    state = world["tmp"] / "st6" / "backup-pull.json"
    rc, err = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state)
    assert rc == 0, err
    assert "state seeded: 2" in err and "0 downloaded" in err
    files = state_files(state)
    assert len(files) == 2 and all(e.get("seeded") for e in files.values())


def test_pull_prunes_by_state_without_listing(world, fake_ssh_serve, unlistable, monkeypatch, capsys):
    dest = world["tmp"] / "icloud7"
    dest.mkdir()
    unlistable(dest)
    state = world["tmp"] / "st7" / "backup-pull.json"
    for stamp in ("20260110-0300", "20260111-0300"):
        assert run_backup(world, stamp).returncode == 0
    rc, err = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state)
    assert rc == 0 and "4 downloaded" in err, err
    assert run_backup(world, "20260112-0300").returncode == 0
    rc, err = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state, retention=2)
    assert rc == 0, err
    assert "2 downloaded" in err and "pruned agent-harbor-20260110-0300.tgz.enc" in err
    assert not (dest / "agent-harbor-20260110-0300.tgz.enc").exists()
    assert not (dest / "agent-harbor-20260110-0300.sha256").exists()
    assert sorted(state_files(state)) == [
        "agent-harbor-20260111-0300.sha256", "agent-harbor-20260111-0300.tgz.enc",
        "agent-harbor-20260112-0300.sha256", "agent-harbor-20260112-0300.tgz.enc",
    ]
    # the pruned image is still on the server: it must not be fetched again
    rc, err = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state, retention=2)
    assert rc == 0 and "0 downloaded" in err and "pruned" not in err, err


def test_pull_prune_permission_error_is_pending_and_exit_zero(
        world, fake_ssh_serve, unlistable, monkeypatch, capsys):
    dest = world["tmp"] / "icloud8"
    dest.mkdir()
    unlistable(dest)
    state = world["tmp"] / "st8" / "backup-pull.json"
    for stamp in ("20260113-0300", "20260114-0300"):
        assert run_backup(world, stamp).returncode == 0
    assert pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state)[0] == 0

    real_unlink = os.unlink

    def deny_unlink(path, *a, **k):
        if os.path.realpath(os.path.dirname(os.fspath(path))) == os.path.realpath(dest):
            raise PermissionError(1, "Operation not permitted", os.fspath(path))
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(os, "unlink", deny_unlink)
    rc, err = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state, retention=1)
    assert rc == 0, err
    assert len([ln for ln in err.splitlines() if ln.startswith("prune pending")]) == 1
    files = state_files(state)
    assert files["agent-harbor-20260113-0300.tgz.enc"]["status"] == "prune_pending"
    assert files["agent-harbor-20260113-0300.sha256"]["status"] == "prune_pending"
    assert (dest / "agent-harbor-20260113-0300.tgz.enc").exists()

    monkeypatch.setattr(os, "unlink", real_unlink)  # permission comes back: pending is retried
    rc, err = pull_inproc(monkeypatch, capsys, fake_ssh_serve, dest, state, retention=1)
    assert rc == 0 and "pruned agent-harbor-20260113-0300.tgz.enc" in err, err
    assert sorted(state_files(state)) == [
        "agent-harbor-20260114-0300.sha256", "agent-harbor-20260114-0300.tgz.enc",
    ]
    assert not (dest / "agent-harbor-20260113-0300.tgz.enc").exists()


def test_hdiutil_transient_errors_are_retried(monkeypatch):
    """Cause of the old flaky serve test: `hdiutil attach` answers 'Resource temporarily
    unavailable' when another image attach is in flight (e.g. a parallel run) and leaves the
    image attached but unmounted. It is now retried after detaching that leftover device."""
    sys.path.insert(0, str(BACKUP))
    try:
        import harbor_backup_common as bc
    finally:
        sys.path.remove(str(BACKUP))
    calls = []

    def fake_run(cmd, input=None, capture_output=True):
        calls.append(cmd)
        if len(calls) < 3:
            err = b"hdiutil: attach failed - Resource temporarily unavailable\n"
            return subprocess.CompletedProcess(cmd, 1, b"", err)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(bc.subprocess, "run", fake_run)
    monkeypatch.setattr(bc.time, "sleep", lambda s: None)
    bc.run_hdiutil(["attach", "x.dmg"])
    assert len(calls) == 3

    calls.clear()

    def auth_fail(cmd, input=None, capture_output=True):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, b"", b"hdiutil: attach failed - Authentication error\n")

    monkeypatch.setattr(bc.subprocess, "run", auth_fail)
    with pytest.raises(SystemExit):
        bc.run_hdiutil(["attach", "x.dmg"])
    assert len(calls) == 1  # a real error is not retried


# --- run records for the watchdog (last_run / last_success) ------------------------------------


def state_doc(state):
    return json.loads(Path(state).read_text())


def test_pull_records_last_run_and_last_success(world, fake_ssh_serve):
    assert run_backup(world, "20260115-0300").returncode == 0
    state = world["tmp"] / "st9" / "backup-pull.json"
    r = run_pull(world, fake_ssh_serve, world["tmp"] / "icloud9", state=state)
    assert r.returncode == 0, r.stderr
    doc = state_doc(state)
    assert doc["version"] == 1 and len(doc["files"]) == 2
    run = doc["last_run"]
    assert run["ok"] is True and run["downloaded"] == 2 and run["failed"] == 0 and run["at"]
    assert doc["last_success"] == run
    # unreachable later: last_run says so, last_success and files are kept
    down = world["tmp"] / "down-ssh9"
    down.write_text("#!/bin/sh\nexit 255\n")
    down.chmod(0o700)
    r2 = run_pull(world, down, world["tmp"] / "icloud9", state=state)
    assert r2.returncode == 0
    doc2 = state_doc(state)
    assert doc2["last_run"]["ok"] is False and doc2["last_run"]["reason"] == "mini unreachable"
    assert doc2["last_success"] == run and doc2["files"] == doc["files"]


def test_pull_failed_download_records_not_ok(world):
    assert run_backup(world, "20260116-0300").returncode == 0
    corrupt = world["tmp"] / "corrupt-ssh10"
    corrupt.write_text(
        "#!/bin/sh\nshift\n"
        f'export SSH_ORIGINAL_COMMAND="$*" HARBOR_BACKUP_STAGING="{world["staging"]}"\n'
        'case "$*" in get*) printf garbage; exit 0;; esac\n'
        f'exec {PY} "{GATEWAY / "harbor-backup-serve"}"\n'
    )
    corrupt.chmod(0o700)
    state = world["tmp"] / "st10" / "backup-pull.json"
    r = run_pull(world, corrupt, world["tmp"] / "icloud10", state=state)
    assert r.returncode == 1
    doc = state_doc(state)
    assert doc["last_run"]["ok"] is False and doc["last_run"]["failed"] == 2
    assert "last_success" not in doc


def test_pull_unreachable_first_run_writes_runs_only_then_seeds(world, fake_ssh_serve):
    state = world["tmp"] / "st11" / "backup-pull.json"
    down = world["tmp"] / "down-ssh11"
    down.write_text("#!/bin/sh\nexit 255\n")
    down.chmod(0o700)
    dest = world["tmp"] / "icloud11"
    assert run_pull(world, down, dest, state=state).returncode == 0
    doc = state_doc(state)
    assert "files" not in doc and doc["last_run"]["ok"] is False
    assert run_backup(world, "20260117-0300").returncode == 0
    r = run_pull(world, fake_ssh_serve, dest, state=state)
    assert r.returncode == 0 and "state seeded: 0" in r.stderr and "reseeding" not in r.stderr
    assert "2 downloaded" in r.stderr and state_doc(state)["last_success"]["ok"] is True


def test_pull_reads_legacy_state_without_run_records(world, fake_ssh_serve):
    assert run_backup(world, "20260118-0300").returncode == 0
    dest = world["tmp"] / "icloud12"
    state = world["tmp"] / "st12" / "backup-pull.json"
    assert run_pull(world, fake_ssh_serve, dest, state=state).returncode == 0
    legacy = {"version": 1, "files": state_doc(state)["files"]}  # the format before last_run
    state.write_text(json.dumps(legacy))
    r = run_pull(world, fake_ssh_serve, dest, state=state)
    assert r.returncode == 0 and "0 downloaded" in r.stderr and "reseeding" not in r.stderr
    doc = state_doc(state)
    assert doc["files"] == legacy["files"] and doc["last_success"]["downloaded"] == 0


# ---- WP1 (2026-10-26): plain encrypted files ----------------------------------------------------


def test_backup_is_plain_openssl_file_and_never_mounts(world, monkeypatch):
    r = run_backup(world, "20260201-0300")
    assert r.returncode == 0, r.stderr
    enc = world["staging"] / "agent-harbor-20260201-0300.tgz.enc"
    assert enc.read_bytes()[:8] == b"Salted__" and stat.S_IMODE(enc.stat().st_mode) == 0o600
    assert not list(world["staging"].glob("*.part"))
    # documented manual recovery: stock openssl + tar, no Agent Harbor code
    out = world["tmp"] / "manual"
    out.mkdir()
    dec = subprocess.run(
        ["/usr/bin/openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-md", "sha256",
         "-pass", f"file:{world['pw']}", "-in", str(enc)], capture_output=True, check=True)
    subprocess.run(["/usr/bin/tar", "-xzf", "-", "-C", str(out)], input=dec.stdout, check=True)
    assert (out / "MANIFEST.txt").exists() and (out / "data" / "agent.sqlite").exists()
    src = (BACKUP / "harbor-backup").read_text() + (BACKUP / "harbor-backup-nightly").read_text()
    assert "hdiutil" not in src.replace("no hdiutil", "")


def test_backup_verification_failure_leaves_nothing(world, monkeypatch, tmp_path):
    """If verification fails (here: openssl decrypt refuses), no file reaches the outbox."""
    fake = tmp_path / "bin"
    fake.mkdir()
    # an openssl that encrypts fine but fails every decrypt
    (fake / "openssl").write_text('#!/bin/sh\ncase "$2" in -d) exit 1;; esac\nexec /usr/bin/openssl "$@"\n')
    (fake / "openssl").chmod(0o755)
    code = (BACKUP / "harbor-backup").read_text().replace(
        "import harbor_backup_common as bc  # noqa: E402",
        f"import harbor_backup_common as bc  # noqa: E402\nbc.OPENSSL = {str(fake / 'openssl')!r}")
    script = tmp_path / "harbor-backup"
    script.write_text(code)
    shutil.copy(BACKUP / "harbor_backup_common.py", tmp_path / "harbor_backup_common.py")
    r = subprocess.run(
        [PY, str(script), "--data-dir", str(world["data"]), "--config-dir", str(world["config"]),
         "--staging", str(world["staging"]), "--passphrase-file", str(world["pw"]), "--now", "20260202-0300"],
        capture_output=True, text=True, timeout=300)
    assert r.returncode != 0 and "verification failed: decryption failed" in r.stderr
    assert list(world["staging"].iterdir()) == []


def test_restore_refuses_unsafe_archive_members(world, tmp_path):
    import tarfile
    evil = tmp_path / "evil"
    evil.mkdir()
    (evil / "x").write_text("x")
    tgz = tmp_path / "evil.tgz"
    with tarfile.open(tgz, "w:gz") as t:
        t.add(evil / "x", arcname="../escape")
    enc = tmp_path / "agent-harbor-20260203-0300.tgz.enc"
    subprocess.run(["/usr/bin/openssl", "enc", "-e", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                    "-md", "sha256", "-salt", "-pass", f"file:{world['pw']}", "-in", str(tgz),
                    "-out", str(enc)], check=True)
    r = subprocess.run([PY, str(BACKUP / "harbor-restore"), str(enc), "--passphrase-file",
                        str(world["pw"]), "--out", str(tmp_path / "o")], capture_output=True, text=True)
    assert r.returncode != 0 and "unsafe archive member" in r.stderr
    assert not (tmp_path / "escape").exists()


def test_pull_tries_targets_in_order(world, fake_ssh_serve, tmp_path):
    assert run_backup(world, "20260204-0300").returncode == 0
    wrapper = tmp_path / "ssh-lan-down"
    # the LAN name does not answer; the Tailscale one does
    wrapper.write_text(f'#!/bin/sh\ncase "$1" in *lan*) exit 255;; esac\nexec "{fake_ssh_serve}" "$@"\n')
    wrapper.chmod(0o700)
    env = dict(os.environ, HARBOR_SSH_CMD=str(wrapper))
    dest = tmp_path / "icloud"
    r = subprocess.run(
        [PY, str(BACKUP / "harbor-backup-pull"), "--target", "miniowner@lan", "--target",
         "miniowner@tailnet", "--identity", "/dev/null", "--dest", str(dest), "--state",
         str(tmp_path / "s.json")], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert "no answer from miniowner@lan" in r.stderr and "2 downloaded" in r.stderr
    assert (dest / "agent-harbor-20260204-0300.tgz.enc").exists()
