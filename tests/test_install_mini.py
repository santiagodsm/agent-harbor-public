"""scripts/install-mini.sh (WP1 2026-10-26: miniowner LaunchAgents, no root), offline.

The installer's library functions are sourced with AH_INSTALL_LIB_ONLY=1 and run against
temporary bare repos, fake launchctl and temp files; nothing here needs root, the mini, the
network or the real ~/Library, ~/.ssh or ~/.claude.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install-mini.sh"
UPLOAD_PACK = "/usr/bin/git-upload-pack"
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def git(*args, cwd=None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def lib(func: str, *args: str, env=None) -> subprocess.CompletedProcess:
    e = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"]}
    e.update(env or {})
    return subprocess.run(
        ["/bin/zsh", "-c", f'AH_INSTALL_LIB_ONLY=1 source "$0"; {func} "$@"', str(SCRIPT), *args],
        capture_output=True, text=True, env=e, timeout=120,
    )


@pytest.fixture
def authoritative(tmp_path):
    """A bare repo like /Users/harbor/repos/agent-harbor.git with main, a side branch, and a
    hostile repo config (a filter driver and fsmonitor) that must never run in root's process."""
    work = tmp_path / "src"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / "scripts").mkdir()
    (work / "scripts" / "install-mini.sh").write_text('print -r -- "fixture-installer $1"\n')
    (work / "README.md").write_text("hello\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "one", cwd=work)
    main_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "task/1-x", cwd=work)
    (work / "unreviewed.txt").write_text("x\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "side", cwd=work)
    side_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "main", cwd=work)
    bare = tmp_path / "agent-harbor.git"
    git("clone", "-q", "--bare", str(work), str(bare))
    git("--git-dir", str(bare), "fetch", "-q", str(work), "task/1-x:task/1-x")
    marker = tmp_path / "PWNED"
    git("--git-dir", str(bare), "config", "filter.evil.smudge", f"touch {marker}; cat")
    git("--git-dir", str(bare), "config", "core.fsmonitor", f"touch {marker}")
    (bare / "info").mkdir(exist_ok=True)
    (bare / "info" / "attributes").write_text("* filter=evil\n")
    return {"bare": bare, "work": work, "main": main_sha, "side": side_sha, "marker": marker}


def fetch(repo, sha, tmp_path, name="w"):
    w = tmp_path / name
    w.mkdir(mode=0o700)
    return lib("fetch_tree", str(repo["bare"]), sha, str(w), UPLOAD_PACK), w


def test_fetch_tree_installs_exact_main_commit_only(authoritative, tmp_path):
    r, w = fetch(authoritative, authoritative["main"], tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (w / "tree" / "README.md").read_text() == "hello\n"
    assert not (w / "tree" / "unreviewed.txt").exists()
    assert not authoritative["marker"].exists(), "harbor's repo config ran in the installer process"
    assert (w / "repo.git").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "bad",
    ["", "abc123", "0" * 40, "G" * 40, "--upload-pack=x", "main"],
)
def test_fetch_tree_rejects_malformed_or_unknown_sha(authoritative, tmp_path, bad):
    r, _ = fetch(authoritative, bad, tmp_path)
    assert r.returncode == 1
    assert not authoritative["marker"].exists()


def test_fetch_tree_rejects_uppercase_or_short_form_of_real_sha(authoritative, tmp_path):
    for i, bad in enumerate((authoritative["main"].upper(), authoritative["main"][:12])):
        r, _ = fetch(authoritative, bad, tmp_path, name=f"w{i}")
        assert r.returncode == 1 and "40 lowercase hex" in r.stdout


def test_fetch_tree_rejects_commit_not_on_main(authoritative, tmp_path):
    r, w = fetch(authoritative, authoritative["side"], tmp_path)
    assert r.returncode == 1 and "not on main" in r.stdout
    assert not (w / "tree").exists()


def test_fetch_tree_rejects_symlinks_in_tree(authoritative, tmp_path):
    work = authoritative["work"]
    os.symlink("/etc/master.passwd", work / "launchd-link.plist")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "link", cwd=work)
    sha = git("rev-parse", "HEAD", cwd=work)
    git("--git-dir", str(authoritative["bare"]), "fetch", "-q", str(work), "main:main")
    r, _ = fetch(authoritative, sha, tmp_path)
    assert r.returncode == 1 and "symlinks" in r.stdout


# ---- launchd: the bootout race (error 5) and rollback --------------------------------------------


@pytest.fixture
def fake_launchctl(tmp_path):
    """launchctl stand-in: a job is 'loaded' while <state>/<label> exists. bootout removes it only
    after a delay (like the real one, which returns before the job is gone); bootstrap of a label
    that is still loaded fails with error 5."""
    state = tmp_path / "ld"
    state.mkdir()
    log = tmp_path / "ld.log"
    script = tmp_path / "launchctl"
    script.write_text(f"""#!/bin/zsh
print -r -- "$*" >> {log}
S={state}
case $1 in
  print) [[ $2 == gui/* && $2 != */*/* ]] && exit 0; [[ -e $S/${{2:t}} ]] ;;
  bootout) [[ -e $S/${{2:t}} ]] || exit 3; ( sleep 1.5; rm -f $S/${{2:t}} ) &! ; exit 0 ;;
  bootstrap) l=$(/usr/libexec/PlistBuddy -c 'Print :Label' $3)
             if [[ -e $S/$l ]]; then print -u2 "Bootstrap failed: 5: Input/output error"; exit 5; fi
             : > $S/$l ;;
  *) exit 0 ;;
esac
""")
    script.chmod(0o755)
    return {"bin": str(script), "state": state, "log": log}


def plist_for(tmp_path, label):
    p = tmp_path / f"{label}.plist"
    p.write_text(f'<?xml version="1.0"?><plist version="1.0"><dict><key>Label</key>'
                 f"<string>{label}</string></dict></plist>")
    return p


def test_relaunch_waits_until_the_old_job_is_gone(tmp_path, fake_launchctl):
    label = "com.agentharbor.coordinator"
    (fake_launchctl["state"] / label).write_text("")  # already loaded
    r = lib("relaunch", label, str(plist_for(tmp_path, label)), env={"AH_LAUNCHCTL": fake_launchctl["bin"]})
    assert r.returncode == 0, r.stdout + r.stderr
    log = fake_launchctl["log"].read_text()
    assert log.count("bootstrap") == 1 and "Bootstrap failed" not in r.stdout  # no race, no retry
    assert log.index("bootout") < log.index("bootstrap")
    assert (fake_launchctl["state"] / label).exists()


def test_relaunch_fails_cleanly_when_job_never_goes(tmp_path, fake_launchctl):
    label = "com.agentharbor.worker"
    (fake_launchctl["state"] / label).write_text("")
    stuck = tmp_path / "stuck"
    stuck.write_text('#!/bin/zsh\n[[ $1 == print || $1 == bootout ]] && exit 0\nexit 5\n')
    stuck.chmod(0o755)
    r = lib("relaunch", label, str(plist_for(tmp_path, label)),
            env={"AH_LAUNCHCTL": str(stuck), "AH_BOOTOUT_WAIT": "1"})
    assert r.returncode == 1 and "still loaded 1 s after bootout" in r.stdout


def test_rollback_boots_out_every_label(tmp_path, fake_launchctl):
    for name in ("coordinator", "worker", "tcc-watch", "backup"):
        (fake_launchctl["state"] / f"com.agentharbor.{name}").write_text("")
    r = lib("rollback", env={"AH_LAUNCHCTL": fake_launchctl["bin"]})
    assert r.returncode == 0, r.stdout
    assert not list(fake_launchctl["state"].iterdir())
    assert r.stdout.count("booted out") == 4 and "PASS  [rollback]" in r.stdout
    # reverse order: backup first, coordinator last
    log = fake_launchctl["log"].read_text().splitlines()
    outs = [ln.split()[1] for ln in log if ln.startswith("bootout")]
    assert outs[0].endswith("backup") and outs[-1].endswith("coordinator")


# ---- preflight, layout, adoption, keys, Claude settings --------------------------------------------


def test_refuses_root_or_another_user(tmp_path):
    r = subprocess.run(["/bin/zsh", str(SCRIPT), "a" * 40], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "AH_EXPECT_USER": "nobody-else"})
    assert r.returncode == 1 and "run as nobody-else" in r.stdout
    text = SCRIPT.read_text()
    main = text.split("main(){")[1]
    # the installer itself never uses sudo (the --accept-harbor-sudo flag name is not a sudo call)
    assert re.search(r"(?<![-\w])sudo\b", main) is None and "$SUDO" not in main


def test_internal_dir_refuses_symlinks_and_external_volumes(tmp_path):
    (tmp_path / "link").symlink_to("/Volumes")
    assert lib("internal_dir", str(tmp_path / "link")).returncode == 1
    assert lib("internal_dir", str(tmp_path / "ok" / "nested")).returncode == 0
    assert (tmp_path / "ok" / "nested").is_dir()


def test_known_hosts_from_local_host_keys(tmp_path):
    keys = tmp_path / "etc"
    keys.mkdir()
    (keys / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAC3Nzabc root@mini\n")
    (tmp_path / "cfg").mkdir()
    out = tmp_path / "cfg" / "known_hosts"
    r = lib("write_known_hosts", str(out), env={"AH_HOST_KEYS_DIR": str(keys)})
    assert r.returncode == 0, r.stdout
    assert out.read_text() == "127.0.0.1,localhost ssh-ed25519 AAAAC3Nzabc\n"
    assert oct(out.stat().st_mode & 0o777) == "0o600"


def test_claude_settings_merge_keeps_keys_and_backs_up(tmp_path):
    f = tmp_path / ".claude" / "settings.json"
    f.parent.mkdir()
    f.write_text(json.dumps({"model": "opus", "env": {"FOO": "1"}, "permissions": {"defaultMode": "auto"}}))
    r = lib("merge_claude_settings", str(f))
    assert r.returncode == 0 and "set" in r.stdout
    data = json.loads(f.read_text())
    assert data == {"model": "opus", "env": {"FOO": "1", "DISABLE_AUTOUPDATER": "1"},
                    "permissions": {"defaultMode": "auto"}}
    assert len(list(f.parent.glob("settings.json.bak-agent-harbor-*"))) == 1
    assert "already set" in lib("merge_claude_settings", str(f)).stdout
    assert len(list(f.parent.glob("settings.json.bak-agent-harbor-*"))) == 1
    f.write_text("{not json")
    r = lib("merge_claude_settings", str(f))
    assert r.returncode != 0 and f.read_text() == "{not json"  # never clobbered
    new = tmp_path / "fresh" / "settings.json"
    assert lib("merge_claude_settings", str(new)).returncode == 0
    assert json.loads(new.read_text()) == {"env": {"DISABLE_AUTOUPDATER": "1"}}


def test_forced_key_for_backup_pull(tmp_path):
    ak = tmp_path / ".ssh" / "authorized_keys"
    ak.parent.mkdir()
    ak.write_text("ssh-ed25519 AAAAother owner@macbook\nssh-ed25519 AAAApull old-unrestricted\n")
    pub = tmp_path / "backup-pull.pub"
    pub.write_text("ssh-ed25519 AAAApull agent-harbor-backup@Owners-MacBook-Pro\n")
    cmd = "/Users/miniowner/agent-harbor/bin/harbor-backup-serve"
    r = lib("ensure_forced_key", str(ak), str(pub), cmd)
    assert r.returncode == 0 and "added" in r.stdout
    lines = ak.read_text().splitlines()
    assert lines == ["ssh-ed25519 AAAAother owner@macbook",
                     f'command="{cmd}",restrict ssh-ed25519 AAAApull agent-harbor-backup-pull']
    assert oct(ak.stat().st_mode & 0o777) == "0o600"
    assert len(list(ak.parent.glob("authorized_keys.bak-agent-harbor-*"))) == 1
    assert "already present" in lib("ensure_forced_key", str(ak), str(pub), cmd).stdout


def test_adopt_db_copies_wal_database_consistently(tmp_path):
    import sqlite3
    src = tmp_path / "src.sqlite"
    con = sqlite3.connect(src)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE schema_migration (version INTEGER)")
    con.executemany("INSERT INTO schema_migration VALUES (?)", [(i,) for i in range(1, 9)])
    con.commit()  # rows still in the -wal file while this connection stays open
    dst = tmp_path / "agent.sqlite"
    r = lib("adopt_db", str(src), str(dst))
    con.close()
    assert r.returncode == 0 and "schema v8" in r.stdout
    assert sqlite3.connect(dst).execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 8
    assert oct(dst.stat().st_mode & 0o777) == "0o600" and not (tmp_path / "agent.sqlite.adopt").exists()


def test_fix_venv_python_pins_the_granted_binary(tmp_path):
    """uv links bin/python through the minor-version dir; a later 3.12.x would silently take over
    without Full Disk Access. The installer points it at the exact granted binary."""
    py = tmp_path / "uv" / "cpython-3.12.12-macos-aarch64-none" / "bin" / "python3.12"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    minor = tmp_path / "uv" / "cpython-3.12-macos-aarch64-none"
    minor.symlink_to(py.parent.parent)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(minor / "bin" / "python3.12")
    (venv / "pyvenv.cfg").write_text(f"home = {minor}/bin\nversion_info = 3.12.12\n")
    r = lib("fix_venv_python", str(venv), str(py))
    assert r.returncode == 0, r.stdout
    assert os.readlink(venv / "bin" / "python") == str(py)
    assert f"home = {py.parent}" in (venv / "pyvenv.cfg").read_text()
    assert "version_info = 3.12.12" in (venv / "pyvenv.cfg").read_text()


def test_installer_shape():
    text = SCRIPT.read_text()
    subprocess.run(["/bin/zsh", "-n", str(SCRIPT)], check=True)
    for needle in (
        "UV_CACHE_DIR=$APP/.cache/uv",  # ~/.cache is a link to HomeData on the mini
        "UV_PYTHON_DOWNLOADS=never",
        "the venv runs $out, not the granted $PY",
        "launchd/mini/$label.plist",
        "--rollback",
        "--launchd-only",
        "DISABLE_AUTOUPDATER",
    ):
        assert needle in text, needle
    assert "LaunchDaemons" not in text.replace("never LaunchDaemons", "")
    assert "set -x" not in text and "echo $" not in text


# ---- the documented one-liner ---------------------------------------------------------------------


# ---- the night-only gateway step ------------------------------------------------------------------


def test_harbor_authorized_keys_adds_door_and_drops_backup_serve(tmp_path):
    ak = tmp_path / "authorized_keys"
    ak.write_text(
        'command="/Users/harbor/bin/harbor-shell macbook-worker",restrict ssh-ed25519 AAAAmac w@mac\n'
        'command="/Users/harbor/bin/harbor-backup-serve",restrict ssh-ed25519 AAAAbak backup@mac\n'
        'command="/Users/harbor/bin/harbor-shell mini-worker",restrict ssh-ed25519 AAAAmini w@mini\n')
    key = "ssh-ed25519 " + "C" * 68
    run = ["/usr/bin/python3", "-I", str(ROOT / "scripts" / "harbor-authorized-keys.py"),
           "--coordinator-merge-key", key, "--file", str(ak)]
    r = subprocess.run(run, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = ak.read_text().splitlines()
    assert len(lines) == 3 and not any("backup-serve" in ln for ln in lines)
    assert lines[-1] == ('command="/Users/harbor/bin/harbor-shell coordinator-merge",restrict,'
                         f'from="127.0.0.1,::1" {key} coordinator-merge@agent-harbor')
    assert oct(ak.stat().st_mode & 0o777) == "0o600"
    assert "already up to date" in subprocess.run(run, capture_output=True, text=True).stdout
    bad = subprocess.run(run[:-3] + ["ssh-ed25519 x\nssh-rsa y", "--file", str(ak)], capture_output=True)
    assert bad.returncode != 0


# ---- review fix 5: stop the jobs before app/ and the venv are replaced ------------------------------


def test_stop_for_swap_boots_out_loaded_jobs_and_waits(tmp_path, fake_launchctl):
    for name in ("coordinator", "worker"):
        (fake_launchctl["state"] / f"com.agentharbor.{name}").write_text("")
    state = str(fake_launchctl["state"])
    r = lib("stop_for_swap; print STOPPED=${(j:,:)STOPPED}; ls " + state + " | wc -l; :",
            env={"AH_LAUNCHCTL": fake_launchctl["bin"]})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "STOPPED=worker,coordinator" in r.stdout  # reverse deploy order
    assert r.stdout.strip().endswith("0")  # really gone (wait_gone), not just asked to go
    assert r.stdout.count("booted out before the swap") == 2


def test_stop_for_swap_refuses_while_a_backup_runs(tmp_path):
    busy = tmp_path / "busy"
    busy.write_text('#!/bin/zsh\n[[ $1 == print ]] && { print "\tstate = running"; exit 0; }\nexit 0\n')
    busy.chmod(0o755)
    r = lib("stop_for_swap", env={"AH_LAUNCHCTL": str(busy)})
    assert r.returncode == 1 and "a backup is running now" in r.stdout


def test_install_stops_jobs_before_the_swap_and_restarts_them():
    text = SCRIPT.read_text()
    e0, e, k = text.index("STEP=e0-stop"), text.index("STEP=e-app"), text.index("STEP=k-$l")
    assert e0 < e < k and "stop_for_swap ||" in text[e0:e]
    assert "restarted on the new code with its current plist" in text
