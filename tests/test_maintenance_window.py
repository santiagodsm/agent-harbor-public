"""Task 0026: selfheal maintenance window for Agent Harbor (2026-10-27).

- ops/harbor-maintenance: start/stop/status, default 30 min, 120 min cap, expiry, validation.
- ops/selfheal/apply-maintenance-window.sh on the live selfheal.sh fixture: applies, idempotent,
  refuses while selfheal runs, atomic, exit 3 on an unexpected file.
- the patched selfheal.sh, run for real in a sandbox HOME with fake commands: a harbor_* service
  in its window is skipped (no fix, no Claude, no alert); after expiry it is handled normally;
  other services are unaffected.
- scripts/install-mini.sh: sets the window before stopping jobs, ends it after the health checks,
  leaves it on a FAIL, and reloads every job it stopped on every exit path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "ops" / "harbor-maintenance"
APPLY = ROOT / "ops" / "selfheal" / "apply-maintenance-window.sh"
FIXTURE = Path(__file__).parent / "fixtures" / "selfheal"  # live mini copy 2026-10-27 (notify patch applied)
INSTALL = ROOT / "scripts" / "install-mini.sh"
ALL = ("harbor_coordinator", "harbor_worker", "harbor_tcc", "harbor_backup")


# ---- the helper ------------------------------------------------------------------------------------


def helper(d: Path, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(d), "HARBOR_MAINT_DIR": str(d / "m")}
    return subprocess.run(
        ["/bin/zsh", str(HELPER), *args], capture_output=True, text=True, env=env, timeout=30
    )


def flag(d: Path, svc: str) -> tuple[int, str]:
    lines = (d / "m" / f"{svc}.until").read_text().split("\n")
    return int(lines[0]), lines[1]


def test_helper_start_default_status_stop(tmp_path):
    t0 = int(time.time())
    r = helper(tmp_path, "start", "harbor_worker")
    assert r.returncode == 0, r.stderr
    until, reason = flag(tmp_path, "harbor_worker")
    assert t0 + 30 * 60 <= until <= int(time.time()) + 30 * 60 and reason == ""
    assert (tmp_path / "m" / "harbor_worker.until").stat().st_mode & 0o077 == 0
    assert not (tmp_path / "m" / "harbor_coordinator.until").exists()  # scoped, never global
    st = helper(tmp_path, "status").stdout
    assert "harbor_worker: in maintenance until" in st and "harbor_coordinator: not in maintenance" in st
    r = helper(tmp_path, "stop", "harbor_worker")
    assert r.returncode == 0 and "maintenance ended" in r.stdout
    assert not (tmp_path / "m" / "harbor_worker.until").exists()
    assert "was not in maintenance" in helper(tmp_path, "stop", "harbor_worker").stdout


def test_helper_all_harbor_list_reason_and_cap(tmp_path):
    r = helper(tmp_path, "start", "all-harbor", "500", "deploy", "abc\x07")
    assert r.returncode == 0 and "over the 120-minute cap" in r.stdout
    for s in ALL:
        until, reason = flag(tmp_path, s)
        assert until <= int(time.time()) + 120 * 60 and reason == "deploy abc "  # control char cleaned
    helper(tmp_path, "stop", "all-harbor")
    r = helper(tmp_path, "start", "harbor_coordinator,harbor_worker", "5", "restart")
    assert r.returncode == 0
    assert sorted(p.name for p in (tmp_path / "m").iterdir()) == [
        "harbor_coordinator.until",
        "harbor_worker.until",
    ]
    assert flag(tmp_path, "harbor_worker")[0] <= int(time.time()) + 5 * 60


def test_helper_rejects_bad_input_and_reports_expired(tmp_path):
    for args in (
        ("start", "mediaapp"),
        ("start", "harbor_worker,ollama"),
        ("start", "harbor_worker", "0"),
        ("stop",),
        ("bogus",),
        ("status", "x"),
    ):
        r = helper(tmp_path, *args)
        assert r.returncode == 2, args
    assert not (tmp_path / "m").exists() or not list((tmp_path / "m").iterdir())  # nothing half-written
    (tmp_path / "m").mkdir(exist_ok=True)
    (tmp_path / "m" / "harbor_tcc.until").write_text(f"{int(time.time()) - 60}\nold\n")
    (tmp_path / "m" / "harbor_backup.until").write_text("garbage\n")
    st = helper(tmp_path, "status").stdout
    assert "harbor_tcc: expired at" in st and "harbor_backup: unreadable flag" in st


# ---- the apply script --------------------------------------------------------------------------------


def copy_fixture(tmp: Path) -> Path:
    d = tmp / "selfheal"
    d.mkdir(exist_ok=True)
    for n in ("selfheal.sh", "README.md"):
        shutil.copy(FIXTURE / n, d / n)
    return d


def apply(d: Path, *extra: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "/bin/zsh",
            str(APPLY),
            "--selfheal",
            str(d / "selfheal.sh"),
            "--readme",
            str(d / "README.md"),
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


# ---- the patched selfheal, run for real in a sandbox -------------------------------------------------

FAKES = {
    # healthz and every web check fail; Pushover "succeeds"
    "curl": 'echo "curl $*" >> $CALLS; case "$*" in *pushover*) exit 0;; esac; exit 7',
    "launchctl": 'echo "launchctl $*" >> $CALLS; exit 1',
    "claude": 'echo "claude $*" >> $CALLS; echo "RESULT: Not fixed"',
    "sleep": "case $1 in 777) exec /bin/sleep 3;; esac; exit 0",  # 777 = SELFHEAL_CLAUDE_TIMEOUT
    "ping": "exit 0",
    "tmutil": "exit 0",
    "networksetup": "exit 0",
    "top": "exit 0",
    "memory_pressure": "exit 0",
    "osascript": "exit 0",
    "open": "exit 0",
    "sqlite3": "exit 0",
}


@pytest.fixture
def sandbox(tmp_path):
    d = copy_fixture(tmp_path)
    assert apply(d).returncode == 0
    home = tmp_path / "home"
    (home / "selfheal").mkdir(parents=True)
    fake = tmp_path / "bin"
    fake.mkdir()
    for name, body in FAKES.items():
        (fake / name).write_text(f"#!/bin/zsh\n{body}\n")
        (fake / name).chmod(0o755)
    src = (d / "selfheal.sh").read_text()
    path_line = next(ln for ln in src.splitlines() if ln.startswith("export PATH="))
    (home / "selfheal" / "selfheal.sh").write_text(
        src.replace(path_line, f"export PATH={fake}:/usr/bin:/bin:/usr/sbin:/sbin", 1)
    )
    vig = home / "monitoring" / "scripts" / "watchdog"
    vig.mkdir(parents=True)
    (vig / "watchdog.sh").write_text(":\n")
    (home / "monitoring" / ".pushover").write_text("PUSHOVER_APP_TOKEN=t\nPUSHOVER_USER_KEY=u\n")
    maint = home / "agent-harbor" / "run" / "maintenance"
    maint.mkdir(parents=True)
    calls = tmp_path / "calls"
    calls.write_text("")

    def run(services: str = "harbor_coordinator harbor_tcc service_a") -> str:
        env = {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CALLS": str(calls),
            "SELFHEAL_ONLY": services,
            "SELFHEAL_CLAUDE_TIMEOUT": "777",
        }
        r = subprocess.run(
            ["/bin/zsh", str(home / "selfheal" / "selfheal.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert r.returncode == 0, r.stderr
        logs = list((home / "selfheal" / "logs").glob("*.log"))
        return logs[0].read_text() if logs else ""

    def set_flag(svc: str, until: int, reason: str = "deploy abc") -> None:
        (maint / f"{svc}.until").write_text(f"{until}\n{reason}\n")

    return {"run": run, "flag": set_flag, "calls": calls, "home": home, "bin": fake}


# ---- the installer -----------------------------------------------------------------------------------


def lib(code: str, env: dict) -> subprocess.CompletedProcess:
    e = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"], **env}
    return subprocess.run(
        ["/bin/zsh", "-c", f'AH_INSTALL_LIB_ONLY=1 source "$0"; {code}', str(INSTALL)],
        capture_output=True,
        text=True,
        env=e,
        timeout=120,
    )


def fake_launchctl(tmp_path: Path, bootstrap_rc: int = 0, fail_first: int = 0) -> dict:
    """A job is loaded while <state>/<label> exists. Each bootstrap records which maintenance flags
    existed at that moment. fail_first: the first N bootstraps fail with error 5."""
    state = tmp_path / "ld"
    state.mkdir()
    log = tmp_path / "ld.log"
    maint = tmp_path / "app" / "run" / "maintenance"
    script = tmp_path / "launchctl"
    script.write_text(f"""#!/bin/zsh
S={state}
case $1 in
  print) [[ $2 == gui/* && $2 != */*/* ]] && exit 0; [[ -e $S/${{2:t}} ]] ;;
  bootout) print -r -- "bootout ${{2:t}}" >> {log}; rm -f $S/${{2:t}} ;;
  bootstrap) l=$(/usr/libexec/PlistBuddy -c 'Print :Label' $3)
             print -r -- "bootstrap $l maint=$(ls {maint} 2>/dev/null | tr '\\n' ' ')" >> {log}
             (( {bootstrap_rc} )) && exit {bootstrap_rc}
             n=$(cat $S.count 2>/dev/null || print 0); print $(( n + 1 )) > $S.count
             (( n < {fail_first} )) && exit 5
             : > $S/$l ;;
  *) exit 0 ;;
esac
""")
    script.chmod(0o755)
    return {"bin": str(script), "state": state, "log": log, "maint": maint}


def plist(dirpath: Path, label: str) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    p = dirpath / f"{label}.plist"
    p.write_text(
        f'<?xml version="1.0"?><plist version="1.0"><dict><key>Label</key>'
        f"<string>{label}</string></dict></plist>"
    )
    return p


def test_restore_stopped_reloads_every_stopped_job_on_exit(tmp_path):
    ld = fake_launchctl(tmp_path)
    la = tmp_path / "LA"
    for name in ("worker", "coordinator", "tcc-watch"):
        plist(la, f"com.agentharbor.{name}")
    (ld["state"] / "com.agentharbor.coordinator").write_text("")  # already back (selected, step k)
    env = {"AH_LAUNCHCTL": ld["bin"], "AH_LAUNCH_AGENTS": str(la), "AH_APP": str(tmp_path / "app")}
    # a FAIL after the swap: worker and tcc-watch (not selected) must not stay unloaded
    r = lib(
        "STOPPED=(tcc-watch worker coordinator backup); trap on_exit EXIT; STEP=k-coordinator; fail boom", env
    )
    assert r.returncode == 1 and "FAIL  [k-coordinator] boom" in r.stdout
    assert (ld["state"] / "com.agentharbor.worker").exists() and (
        ld["state"] / "com.agentharbor.tcc-watch"
    ).exists()
    assert r.stdout.count("RESTORED") == 2
    assert ld["log"].read_text().count("bootstrap com.agentharbor.coordinator") == 0  # loaded: left alone
    assert "WARNING com.agentharbor.backup was stopped for the swap and could NOT be loaded again" in r.stdout


def test_maint_start_and_stop_write_the_flags(tmp_path):
    app = tmp_path / "app"
    env = {"AH_APP": str(app)}
    r = lib(
        f"maint_start {HELPER} 'install-mini abc' coordinator tcc-watch; print ON=${{(j:,:)MAINT_ON}}", env
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ON=harbor_coordinator,harbor_tcc" in r.stdout
    m = app / "run" / "maintenance"
    assert sorted(p.name for p in m.iterdir()) == ["harbor_coordinator.until", "harbor_tcc.until"]
    until, reason = (m / "harbor_tcc.until").read_text().split("\n")[:2]
    assert int(until) <= int(time.time()) + 30 * 60 and reason == "install-mini abc"
    r = lib(f"MAINT_ON=(harbor_coordinator harbor_tcc); maint_stop {HELPER}; print ON=$#MAINT_ON", env)
    assert r.returncode == 0 and "ON=0" in r.stdout and not list(m.iterdir())


def launchd_only_world(
    tmp_path: Path, bootstrap_rc: int = 0, fail_first: int = 0
) -> tuple[list[str], dict, dict]:
    """A complete installed app at SHA for `install-mini.sh SHA --agents backup --launchd-only`."""
    sha = "a" * 40
    app = tmp_path / "app"
    (app / "app" / "launchd" / "mini").mkdir(parents=True)
    (app / "app" / "ops").mkdir()
    (app / "app" / ".installed-commit").write_text(sha + "\n")
    shutil.copy(ROOT / "launchd/mini/com.agentharbor.backup.plist", app / "app/launchd/mini/")
    shutil.copy(HELPER, app / "app" / "ops" / "harbor-maintenance")
    exe = tmp_path / "exe"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    ld = fake_launchctl(tmp_path, bootstrap_rc, fail_first)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "AH_HOME": str(tmp_path),
        "AH_APP": str(app),
        "AH_PY": str(exe),
        "AH_CLAUDE": str(exe),
        "AH_UV": str(exe),
        "AH_LAUNCHCTL": ld["bin"],
        "AH_LAUNCH_AGENTS": str(tmp_path / "LA"),
        "AH_EXPECT_USER": subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip(),
        "AH_SELFHEAL_DIR": str(tmp_path / "selfheal"),
    }
    return ["/bin/zsh", str(INSTALL), sha, "--agents", "backup", "--launchd-only"], env, ld


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_install_sets_the_window_before_reloading_and_clears_it_after(tmp_path):
    cmd, env, ld = launchd_only_world(tmp_path)
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "selfheal maintenance window started for harbor_backup" in r.stdout
    assert "PASS  [l-maint] selfheal maintenance window ended" in r.stdout
    assert "bootstrap com.agentharbor.backup maint=harbor_backup.until" in ld["log"].read_text()
    assert not list(ld["maint"].iterdir())  # given back to selfheal


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_install_failure_leaves_the_window_to_expire(tmp_path):
    cmd, env, ld = launchd_only_world(tmp_path, bootstrap_rc=5)
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1 and "FAIL  [k-backup]" in r.stdout
    assert [p.name for p in ld["maint"].iterdir()] == ["harbor_backup.until"]
    assert "left to expire" in r.stdout


def test_install_order_window_before_any_bootout():
    text = INSTALL.read_text()
    main = text[text.index("main(){") :]
    assert main.index("maint_begin $TREE/ops/harbor-maintenance") < main.index("stop_for_swap ||")
    assert main.index("STEP=a-maint") < main.index("relaunch $label $plist")
    assert main.index("maint_stop $TREE/ops/harbor-maintenance") > main.index("restarted on the new code")
    assert "trap on_exit EXIT" in text and "ops/harbor-maintenance gateway/harbor-backup-serve" in text


# ---- review fixes (2026-10-27) -----------------------------------------------------------------------


def test_helper_never_shortens_a_window_and_reports_created_extended_kept(tmp_path):
    later = int(time.time()) + 60 * 60
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "harbor_worker.until").write_text(f"{later}\nOwner by hand\n")
    r = helper(tmp_path, "start", "harbor_worker,harbor_tcc", "10", "deploy")
    assert r.returncode == 0, r.stderr
    assert "harbor_worker: kept, maintenance until" in r.stdout and "(Owner by hand)" in r.stdout
    assert "harbor_tcc: created, maintenance until" in r.stdout
    assert flag(tmp_path, "harbor_worker") == (later, "Owner by hand")  # untouched
    r = helper(tmp_path, "start", "harbor_worker", "90", "deploy")
    assert "harbor_worker: extended," in r.stdout and flag(tmp_path, "harbor_worker")[0] > later


@pytest.mark.parametrize("args", [("start", ""), ("start", "harbor_worker,,harbor_tcc"), ("stop", "")])
def test_helper_rejects_empty_service_names(tmp_path, args):
    r = helper(tmp_path, *args)
    assert r.returncode == 2 and "empty service name" in r.stderr
    assert not (tmp_path / "m").exists() or not list((tmp_path / "m").iterdir())


def test_helper_status_and_start_with_a_symlinked_flag(tmp_path):
    (tmp_path / "m").mkdir()
    target = tmp_path / "elsewhere"
    target.write_text(f"{int(time.time()) + 600}\nx\n")
    (tmp_path / "m" / "harbor_tcc.until").symlink_to(target)
    assert (
        "harbor_tcc: flag" in helper(tmp_path, "status").stdout
        and "is a symlink" in helper(tmp_path, "status").stdout
    )
    r = helper(tmp_path, "start", "harbor_tcc", "5")
    assert r.returncode == 0 and "harbor_tcc: created," in r.stdout  # the link is not a window
    f = tmp_path / "m" / "harbor_tcc.until"
    assert not f.is_symlink() and target.read_text().endswith("\nx\n")  # replaced, not written through


def orphan_sleep(secs: int) -> int:
    """A process like a selfheal run: not our child (launchd reaps it), so kill -0 fails once it ends."""
    r = subprocess.run(
        ["/bin/sh", "-c", f"/bin/sleep {secs} >/dev/null 2>&1 & echo $!"], capture_output=True, text=True
    )
    return int(r.stdout.strip())


# -- installer: selfheal wait (fix 1), STOPPED before bootout (fix 2), window size/renewal (fix 4) --


def test_wait_selfheal_waits_for_a_live_run_then_times_out(tmp_path):
    sh = tmp_path / "selfheal"
    (sh / ".lock").mkdir(parents=True)
    env = {"AH_SELFHEAL_DIR": str(sh), "AH_SELFHEAL_POLL": "0.2"}
    assert lib("wait_selfheal", env).returncode == 0  # lock without pid: nothing to wait for
    (sh / ".lock" / "pid").write_text("999999\n")  # dead pid (stale lock)
    assert "waiting" not in lib("wait_selfheal", env).stdout
    pid = orphan_sleep(2)
    (sh / ".lock" / "pid").write_text(f"{pid}\n")
    t0 = time.time()
    r = lib("wait_selfheal", env)
    assert r.returncode == 0 and time.time() - t0 >= 1.5
    assert f"a selfheal run (pid {pid}) is in progress" in r.stdout and "selfheal run ended" in r.stdout
    (sh / ".lock" / "pid").write_text(f"{os.getpid()}\n")
    r = lib("wait_selfheal", {**env, "AH_SELFHEAL_WAIT": "1"})
    assert r.returncode == 1


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_launchd_only_refuses_and_clears_the_window_while_selfheal_keeps_running(tmp_path):
    cmd, env, ld = launchd_only_world(tmp_path)
    (ld["state"] / "com.agentharbor.backup").write_text("")
    (tmp_path / "selfheal" / ".lock").mkdir(parents=True)
    (tmp_path / "selfheal" / ".lock" / "pid").write_text(f"{os.getpid()}\n")
    env.update(AH_SELFHEAL_WAIT="1", AH_SELFHEAL_POLL="0.2")
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1 and "FAIL  [a-maint] selfheal still running" in r.stdout
    assert not list(ld["maint"].iterdir())  # window cleared
    assert not ld["log"].exists() and (ld["state"] / "com.agentharbor.backup").exists()  # untouched


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_launchd_only_bootstrap_failing_three_times_is_restored_on_exit(tmp_path):
    cmd, env, ld = launchd_only_world(tmp_path, fail_first=3)
    (ld["state"] / "com.agentharbor.backup").write_text("")  # loaded before: relaunch boots it out
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1 and "FAIL  [k-backup] loading com.agentharbor.backup" in r.stdout
    assert "RESTORED com.agentharbor.backup" in r.stdout  # the EXIT trap knew about it
    assert (ld["state"] / "com.agentharbor.backup").exists()
    assert "left to expire" in r.stdout and list(ld["maint"].iterdir())  # something was touched


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
@pytest.mark.parametrize(("wait", "minutes"), [("3600", 90), ("36000", 120)])
def test_window_covers_the_backup_wait(tmp_path, wait, minutes):
    cmd, env, ld = launchd_only_world(tmp_path, bootstrap_rc=5)  # fails at k: the flag stays
    env.update(AH_BACKUP_WAIT=wait, AH_MAINT_MINUTES="30")
    t0 = int(time.time())
    r = subprocess.run([*cmd, "--run-backup"], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1
    until = int((ld["maint"] / "harbor_backup.until").read_text().split("\n")[0])
    assert t0 + minutes * 60 <= until <= int(time.time()) + minutes * 60


def test_maint_renew_extends_and_stop_removes_only_created_flags(tmp_path):
    app = tmp_path / "app"
    m = app / "run" / "maintenance"
    m.mkdir(parents=True)
    theirs = int(time.time()) + 50 * 60
    (m / "harbor_worker.until").write_text(f"{theirs}\nOwner\n")
    env = {"AH_APP": str(app)}
    r = lib(
        f"maint_start {HELPER} 'install-mini abc' coordinator worker; print ON=${{(j:,:)MAINT_ON}};"
        f" print -r -- $(( $(date +%s) + 60 )) > {m}/harbor_coordinator.until; WIN_MIN=30; maint_renew;"
        " maint_stop; print LEFT=$(ls " + str(m) + ")",
        env,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ON=harbor_coordinator\n" in r.stdout  # the worker window was someone else's
    assert "LEFT=harbor_worker.until" in r.stdout
    assert int((m / "harbor_worker.until").read_text().split("\n")[0]) == theirs
    # renewal: the 1-minute flag was pushed back out to 30 min before the stop removed it
    r = lib(
        f"MAINT_HELPER={HELPER}; MAINT_ALL=(harbor_tcc); WIN_MIN=30; "
        f"print -r -- $(( $(date +%s) + 60 )) > {m}/harbor_tcc.until; maint_renew",
        env,
    )
    assert int((m / "harbor_tcc.until").read_text().split("\n")[0]) >= int(time.time()) + 29 * 60


def test_on_exit_clears_the_window_only_when_nothing_was_touched(tmp_path):
    app = tmp_path / "app"
    m = app / "run" / "maintenance"
    env = {"AH_APP": str(app), "AH_LAUNCHCTL": "/usr/bin/false"}
    base = f"maint_start {HELPER} t worker >/dev/null; trap on_exit EXIT; STEP=c-source; "
    r = lib(base + "fail boom", env)
    assert r.returncode == 1 and "window cleared" in r.stdout and not list(m.iterdir())
    r = lib(base + "CHANGED=1; fail boom", env)
    assert "left to expire" in r.stdout and list(m.iterdir())
    for p in m.iterdir():
        p.unlink()
    r = lib(base + "exit 0", env)  # success path: the caller ends it (maint_stop), never on_exit
    assert "window cleared" not in r.stdout


# -- the full (non --launchd-only) path: --no-launchd refusal (fix 3), wait before the swap (fix 1) --

TREE_FILES = (
    "pyproject.toml",
    "uv.lock",
    "src/agent_harbor/cli.py",
    "backup/harbor-backup",
    "backup/harbor-backup-nightly",
    "backup/harbor-restore",
    "backup/harbor_backup_common.py",
    "ops/harbor-tcc-watch",
    "ops/harbor-fda-run",
    "ops/harbor-watchdog",
    "ops/harbor-say",  # task 0064
    "gateway/harbor-backup-serve",
)


def full_world(tmp_path: Path) -> tuple[list[str], dict, dict]:
    genv = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def git(*a, cwd=None):
        return subprocess.run(
            ["git", *a], cwd=cwd, env=genv, check=True, capture_output=True, text=True
        ).stdout.strip()

    work = tmp_path / "src"
    for f in TREE_FILES:
        (work / f).parent.mkdir(parents=True, exist_ok=True)
        (work / f).write_text("x\n")
    (work / "ops").mkdir(exist_ok=True)
    shutil.copy(HELPER, work / "ops" / "harbor-maintenance")
    plist(work / "launchd" / "mini", "com.agentharbor.coordinator")
    git("init", "-q", "-b", "main", cwd=work)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "one", cwd=work)
    sha = git("rev-parse", "HEAD", cwd=work)
    bare = tmp_path / "bare.git"
    git("clone", "-q", "--bare", str(work), str(bare))
    cmd, env, ld = launchd_only_world(tmp_path)
    keys = tmp_path / "hostkeys"
    keys.mkdir()
    (keys / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAC3Nza fake\n")
    (tmp_path / "app" / "config").mkdir(parents=True)
    (tmp_path / "app" / "config" / "secrets.env").write_text("TELEGRAM_BOT_TOKEN=x\n")
    env.update(AH_SOURCE=str(bare), AH_UPLOAD_PACK="/usr/bin/git-upload-pack", AH_HOST_KEYS_DIR=str(keys))
    plist(tmp_path / "LA", "com.agentharbor.coordinator")  # its current plist
    (ld["state"] / "com.agentharbor.coordinator").write_text("")  # live system: coordinator loaded
    return ["/bin/zsh", str(INSTALL), sha, "--agents", "coordinator"], env, ld


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_no_launchd_on_a_live_system_refuses_before_any_window_or_stop(tmp_path):
    cmd, env, ld = full_world(tmp_path)
    r = subprocess.run([*cmd, "--no-launchd"], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1 and "FAIL  [e0-stop]" in r.stdout
    assert "first install only" in r.stdout and "Upgrade with a full install" in r.stdout
    assert not ld["maint"].exists() or not list(ld["maint"].iterdir())
    assert (ld["state"] / "com.agentharbor.coordinator").exists() and not ld["log"].exists()


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_full_install_waits_for_selfheal_before_stopping_and_restores_on_fail(tmp_path):
    cmd, env, ld = full_world(tmp_path)
    sh = tmp_path / "selfheal" / ".lock"
    sh.mkdir(parents=True)
    (sh / "pid").write_text(f"{orphan_sleep(2)}\n")
    env.update(AH_SELFHEAL_POLL="0.2")
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    out = r.stdout
    # the stub uv makes step f fail after the swap: the coordinator stopped in e0 comes back on exit
    assert r.returncode == 1 and "FAIL  [f-venv]" in out, out
    assert out.index("selfheal maintenance window started") < out.index("a selfheal run (pid")
    assert out.index("selfheal run ended") < out.index("booted out before the swap")
    assert "RESTORED com.agentharbor.coordinator" in out
    assert (ld["state"] / "com.agentharbor.coordinator").exists()
    assert "left to expire" in out and sorted(x.name for x in ld["maint"].iterdir()) == [
        f"{s}.until" for s in sorted(ALL)
    ]


