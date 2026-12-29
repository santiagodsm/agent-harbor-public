"""harbor-backup-nightly: volume guard, transient passphrase file, real backup + restore."""

from __future__ import annotations

import plistlib
import sqlite3
import stat
import subprocess
import time
from pathlib import Path

import pytest
from capabilities import can_query_disks, needs
from conftest import BACKUP, PY, ROOT

pytestmark = needs(can_query_disks(), "diskutil info")

NIGHTLY = BACKUP / "harbor-backup-nightly"
PASSPHRASE = "nightly-test-passphrase-7"


def real_uuid(path: Path) -> str:
    out = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", str(path)],
                         capture_output=True, check=True).stdout
    return plistlib.loads(out)["VolumeUUID"]


def make_db(path: Path, table: str, rows: int):
    con = sqlite3.connect(str(path))
    con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany(f"INSERT INTO {table} (v) VALUES (?)", [(f"r{i}",) for i in range(rows)])
    con.commit()
    con.close()


@pytest.fixture
def home(tmp_path):
    app = tmp_path / "agent-harbor"
    data, config, vol = app / "data", app / "config", tmp_path / "vol"
    for d in (data, config, vol):
        d.mkdir(parents=True)
    make_db(data / "agent.sqlite", "task", 2)
    (config / "coordinator.toml").write_text('name = "x"\n')
    sec = config / "secrets.env"
    sec.write_text(
        "# comment line\nTELEGRAM_BOT_TOKEN=placeholder-not-real\n"
        f"BACKUP_PASSPHRASE=\nBACKUP_PASSPHRASE={PASSPHRASE}\nCOORDINATOR_API_TOKEN_MINI_WORKER=\n"
    )
    sec.chmod(0o600)
    calls = tmp_path / "security-calls"
    security = tmp_path / "security"  # fake Keychain: no Pushover keys, records lookups
    security.write_text(f'#!/bin/sh\necho "$*" >> {calls}\nexit 44\n')
    security.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "HARBOR_APP_ROOT": str(app),
        # "/" is a real mount point with a stable UUID; the destination lives under tmp.
        "HARBOR_VOLUME_PATH": "/",
        "HARBOR_VOLUME_UUID": real_uuid(Path("/")),
        "HARBOR_BACKUP_DEST": str(vol / "agent-harbor" / "backups"),
        "HARBOR_BACKUP_CMD": str(BACKUP / "harbor-backup"),
        "HARBOR_SECURITY_BIN": str(security),
        "HARBOR_CURL": "/usr/bin/false",
    }
    return dict(app=app, data=data, config=config, vol=vol, env=env, tmp=tmp_path, calls=calls)


def run_nightly(env, **over):
    e = dict(env)
    e.update(over)
    return subprocess.run(["/bin/zsh", str(NIGHTLY)], env=e, capture_output=True, text=True,
                          timeout=300)


def dest(home) -> Path:
    return Path(home["env"]["HARBOR_BACKUP_DEST"])


def outbox(home) -> Path:
    return home["app"] / "backups" / "outbox"


def test_scripts_parse():
    r = subprocess.run(["/bin/zsh", "-n", str(NIGHTLY)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_backup_pull_launchagent_plist():
    path = ROOT / "launchd" / "com.agentharbor.backup-pull.plist"
    r = subprocess.run(["/usr/bin/plutil", "-lint", str(path)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    p = plistlib.loads(path.read_bytes())
    assert p["Label"] == "com.agentharbor.backup-pull"
    assert "UserName" not in p  # a user LaunchAgent, runs as owner
    assert p["StartInterval"] == 3600 and p["RunAtLoad"] is True
    assert p["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    args = p["ProgramArguments"]
    assert args[:2] == ["/usr/bin/python3", "/Users/laptopowner/agent-system/bin/harbor-backup-pull"]
    pairs = list(zip(args[2::2], args[3::2]))
    assert [v for k, v in pairs if k == "--target"] == [
        "miniowner@mac-mini.local",  # LAN first
        "miniowner@mac-mini.tail0000.ts.net",  # then Tailscale
    ]
    opts = dict(pairs)
    assert opts["--identity"] == "/Users/laptopowner/.ssh/agent-harbor-backup"
    icloud = "/Users/laptopowner/Library/Mobile Documents/com~apple~CloudDocs/AgentHarbor-Backups"
    assert opts["--dest"] == icloud
    log = "/Users/laptopowner/agent-system/logs/backup-pull.log"
    assert p["StandardOutPath"] == log and p["StandardErrorPath"] == log
    assert not any(a.startswith("~") for a in args)  # launchd does not expand ~


def test_happy_path_outbox_and_drive_copy_restorable(home, tmp_path):
    r = run_nightly(home["env"])
    assert r.returncode == 0, r.stdout + r.stderr
    local = sorted(outbox(home).glob("agent-harbor-*.tgz.enc"))
    assert len(local) == 1 and (outbox(home) / (local[0].name.split(".")[0] + ".sha256")).exists()
    copies = sorted(dest(home).glob("agent-harbor-*.tgz.enc"))
    assert [c.name for c in copies] == [local[0].name]
    assert copies[0].read_bytes() == local[0].read_bytes()
    assert not list(dest(home).glob("*.part"))
    assert stat.S_IMODE(dest(home).stat().st_mode) == 0o700
    assert list((home["app"] / "run").glob("backup-pass.*")) == []  # transient passphrase gone
    assert "copied to" in r.stdout
    pw = tmp_path / "pw"
    pw.write_bytes(PASSPHRASE.encode())
    pw.chmod(0o600)
    out = tmp_path / "restored"
    rr = subprocess.run([PY, str(BACKUP / "harbor-restore"), str(copies[0]), "--passphrase-file",
                         str(pw), "--out", str(out)], capture_output=True, text=True, timeout=300)
    assert rr.returncode == 0, rr.stdout + rr.stderr
    assert "PASS" in rr.stdout and not list(out.rglob("*.env"))


def test_passphrase_file_has_no_newline_and_is_deleted(home, tmp_path):
    capture = tmp_path / "captured"
    fake = tmp_path / "fake-backup"
    fake.write_text(
        "#!/bin/zsh\n"
        "while (( $# )); do case $1 in --passphrase-file) pf=$2;; --staging) out=$2;; esac; shift;"
        " done\n"
        f"stat -f %Lp $pf > {capture}.mode\n"
        f"cat $pf > {capture}\n"
        "print x > $out/agent-harbor-20260101-0300.tgz.enc\n"
        "print y > $out/agent-harbor-20260101-0300.sha256\n"
        "print -r -- $out/agent-harbor-20260101-0300.tgz.enc\n"
    )
    fake.chmod(0o755)
    r = run_nightly(home["env"], HARBOR_BACKUP_CMD=str(fake))
    assert r.returncode == 0, r.stdout + r.stderr
    assert capture.read_bytes() == PASSPHRASE.encode()  # exact bytes, no trailing newline
    assert Path(str(capture) + ".mode").read_text().strip() == "600"
    assert list((home["app"] / "run").glob("backup-pass.*")) == []


def test_uuid_mismatch_fails_closed_keeps_outbox_copy(home):
    r = run_nightly(home["env"], HARBOR_VOLUME_UUID="00000000-0000-0000-0000-000000000000")
    assert r.returncode == 2
    assert "refusing to write" in r.stdout and "safe in the internal outbox" in r.stdout
    assert not (home["vol"] / "agent-harbor").exists()  # nothing created on the "drive"
    assert len(list(outbox(home).glob("*.tgz.enc"))) == 1
    assert "pushover-claude-token" in home["calls"].read_text()  # an alert was attempted


def test_missing_volume_fails_closed(home):
    gone = home["tmp"] / "not-mounted"
    r = run_nightly(home["env"], HARBOR_VOLUME_PATH=str(gone),
                    HARBOR_BACKUP_DEST=str(gone / "agent-harbor" / "backups"))
    assert r.returncode == 2 and "missing" in r.stdout
    assert not gone.exists()


def test_plain_directory_is_not_a_volume(home):
    # /Volumes/HomeData recreated as an empty folder on the internal disk must be refused.
    fake = home["tmp"] / "HomeData"
    fake.mkdir()
    r = run_nightly(home["env"], HARBOR_VOLUME_PATH=str(fake),
                    HARBOR_BACKUP_DEST=str(fake / "agent-harbor" / "backups"))
    assert r.returncode == 2
    assert not (fake / "agent-harbor").exists()


def test_hung_drive_is_abandoned_after_the_timeout(home, tmp_path):
    """A diskutil that never answers stands in for the hung drive: the run ends on time."""
    hang = tmp_path / "diskutil"
    hang.write_text("#!/bin/sh\nexec sleep 600\n")
    hang.chmod(0o755)
    t0 = time.monotonic()
    r = run_nightly(home["env"], HARBOR_DISKUTIL=str(hang), HARBOR_DRIVE_TIMEOUT="2")
    assert time.monotonic() - t0 < 60
    assert r.returncode == 2 and "external drive not responding" in r.stdout
    assert len(list(outbox(home).glob("*.tgz.enc"))) == 1


def test_empty_passphrase_fails(home):
    sec = home["config"] / "secrets.env"
    sec.write_text("TELEGRAM_BOT_TOKEN=x\nBACKUP_PASSPHRASE=\n")
    r = run_nightly(home["env"])
    assert r.returncode == 1
    assert "BACKUP_PASSPHRASE is empty" in r.stdout
    assert not dest(home).exists()


def test_drive_retention_keeps_newest(home, tmp_path):
    d = dest(home)
    d.mkdir(parents=True)
    for day in ("01", "02", "03"):
        (d / f"agent-harbor-202601{day}-0300.tgz.enc").write_text("old")
        (d / f"agent-harbor-202601{day}-0300.sha256").write_text("old")
    r = run_nightly(home["env"], HARBOR_BACKUP_RETENTION="2")
    assert r.returncode == 0, r.stdout
    names = sorted(p.name for p in d.glob("*.tgz.enc"))
    assert len(names) == 2 and names[0] == "agent-harbor-20260103-0300.tgz.enc"
    assert not (d / "agent-harbor-20260101-0300.sha256").exists()
