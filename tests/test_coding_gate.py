"""Task 0034 (night 1, W2): the accept-the-sudo-rule switch for coding and the installer fixes (tcc-
watch first run up to 120 s, no stray `i=1`).

The refusal without the switch is covered by tests/test_coding_review_fixes.py and must keep
passing unchanged."""

from __future__ import annotations

import dataclasses
import os
import plistlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import test_phase3_review_merge as p3
from phase1_helpers import MACBOOK_TOKEN, MINI_TOKEN

from agent_harbor.worker import coding_gate
from agent_harbor.worker.settings import WorkerConfig

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts/install-mini.sh"
WORKER_PLIST = ROOT / "launchd/mini/com.agentharbor.worker.plist"
world = p3.world  # fixture re-export
macos = pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")


def lib(func: str, *args: str, env: dict) -> subprocess.CompletedProcess:
    e = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"], **env}
    return subprocess.run(
        ["/bin/zsh", "-c", f'AH_INSTALL_LIB_ONLY=1 source "$0"; {func} "$@"', str(INSTALL), *args],
        capture_output=True,
        text=True,
        env=e,
        timeout=60,
    )


def fake_sudo(tmp_path: Path, rc: int) -> dict:
    p = tmp_path / f"sudo{rc}"
    p.write_text(f"#!/bin/sh\nexit {rc}\n")
    p.chmod(0o700)
    return {"AH_SUDO": str(p)}


# ---- worker side -----------------------------------------------------------------------------------


def test_from_env_reads_the_accept_switch():
    assert WorkerConfig.from_env({"HARBOR_ACCEPT_HARBOR_SUDO": "1"}).harbor_sudo_accepted is True
    assert WorkerConfig.from_env({"HARBOR_ACCEPT_HARBOR_SUDO": "0"}).harbor_sudo_accepted is False
    assert WorkerConfig.from_env({}).harbor_sudo_accepted is False


def test_gate_keeps_coding_on_only_with_the_switch(caplog, tmp_path):
    marker = tmp_path / "coding-accept-harbor-sudo"
    marker.write_text("accepted\n")
    cfg = WorkerConfig(
        dev_enabled=True, review_enabled=True, harbor_sudo_accepted=True, harbor_sudo_accept_marker=marker
    )
    with caplog.at_level("WARNING", logger="agent_harbor.worker.coding_gate"):
        on = coding_gate.apply(cfg, check=lambda: True)
    assert (on.dev_enabled, on.review_enabled, on.harbor_sudo_open) == (True, True, True)
    assert any(r.levelname == "WARNING" and "agent-harbor-temp" in r.message for r in caplog.records)
    # without the switch: the old refusal
    off = coding_gate.apply(dataclasses.replace(cfg, harbor_sudo_accepted=False), check=lambda: True)
    assert (off.dev_enabled, off.review_enabled, off.harbor_sudo_open) == (False, False, True)
    # rule gone: plain "closed", switch irrelevant
    closed = coding_gate.apply(cfg, check=lambda: False)
    assert (closed.dev_enabled, closed.harbor_sudo_open) == (True, False)


def test_switch_without_the_marker_file_is_not_accepted(tmp_path, caplog):
    """Review fix 7: HARBOR_ACCEPT_HARBOR_SUDO=1 alone (no installer marker) = the old refusal."""
    marker = tmp_path / "coding-accept-harbor-sudo"
    cfg = WorkerConfig.from_env(
        {"HARBOR_DEV_ENABLED": "1", "HARBOR_REVIEW_ENABLED": "1", "HARBOR_ACCEPT_HARBOR_SUDO": "1",
         "HARBOR_ACCEPT_HARBOR_SUDO_MARKER": str(marker)}
    )
    assert cfg.harbor_sudo_accept_marker == marker
    with caplog.at_level("ERROR", logger="agent_harbor.worker.coding_gate"):
        off = coding_gate.apply(cfg, check=lambda: True)
    assert (off.dev_enabled, off.review_enabled, off.harbor_sudo_open, off.harbor_sudo_accepted) == (
        False, False, True, False)
    assert any("marker" in r.message for r in caplog.records)
    marker.write_text("x\n")
    on = coding_gate.apply(cfg, check=lambda: True)
    assert (on.dev_enabled, on.review_enabled, on.harbor_sudo_accepted) == (True, True, True)


def test_status_full_shows_the_gate_open_and_accepted(world):
    shelly = world.worker(MINI_TOKEN)
    shelly.cfg = dataclasses.replace(shelly.cfg, harbor_sudo_open=True, harbor_sudo_accepted=True)
    assert shelly.capabilities()["harbor_sudo"] == "accepted"
    shelly.register()
    inky = world.worker(MACBOOK_TOKEN)
    inky.cfg = dataclasses.replace(inky.cfg, harbor_sudo_open=False)
    inky.register()
    text = world.h.service.status_text()
    assert "Coding gate 🐢 Shelly" in text and "gate open, accepted by setting" in text
    assert "stay ON" in text and "forced OFF" not in text
    assert "refused (checked at start)" in text  # Inky unchanged
    assert re.search(r"Shelly: online.*can [^\n]*dev[^\n]*review", text)


# ---- installer: the switch -------------------------------------------------------------------------


def test_enable_dev_with_accept_succeeds_while_the_rule_works(tmp_path):
    marker, accept = tmp_path / "coding-enabled", tmp_path / "coding-accept-harbor-sudo"
    r = lib("enable_dev", str(marker), env=fake_sudo(tmp_path, 0))  # no switch: refused as before
    assert r.returncode == 1 and "--accept-harbor-sudo" in r.stdout and not marker.exists()
    r = lib("enable_dev", str(marker), str(accept), env=fake_sudo(tmp_path, 0))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING coding ON" in r.stdout and "agent-harbor-temp" in r.stdout
    assert marker.exists() and accept.exists() and accept.stat().st_mode & 0o077 == 0
    # rule gone: the acceptance is not needed and is removed
    r = lib("enable_dev", str(marker), str(accept), env=fake_sudo(tmp_path, 1))
    assert r.returncode == 0 and marker.exists() and not accept.exists()


@macos
def test_apply_coding_writes_the_accept_switch(tmp_path):
    p, marker, accept = tmp_path / "w.plist", tmp_path / "coding-enabled", tmp_path / "accept"

    def run(sudo_rc: int) -> tuple[subprocess.CompletedProcess, tuple]:
        shutil.copy(WORKER_PLIST, p)
        r = lib("apply_coding", str(p), str(marker), str(accept), env=fake_sudo(tmp_path, sudo_rc))
        e = plistlib.loads(p.read_bytes())["EnvironmentVariables"]
        return r, (e["HARBOR_DEV_ENABLED"], e["HARBOR_REVIEW_ENABLED"], e["HARBOR_ACCEPT_HARBOR_SUDO"])

    shipped = plistlib.loads(WORKER_PLIST.read_bytes())["EnvironmentVariables"]
    assert shipped["HARBOR_ACCEPT_HARBOR_SUDO"] == "0"
    marker.write_text("enabled\n")
    r, flags = run(0)  # rule open, not accepted: kept off
    assert flags == ("0", "0", "0") and "WARNING kept off" in r.stdout
    accept.write_text("accepted\n")
    r, flags = run(0)  # rule open, accepted: on, loudly
    assert r.returncode == 0 and flags == ("1", "1", "1") and "WITH the temporary sudoers rule" in r.stdout
    r, flags = run(1)  # rule gone: on, acceptance dropped so a returning rule is refused again
    assert flags == ("1", "1", "0") and "sudo -n -u harbor refused" in r.stdout and not accept.exists()
    r, flags = run(0)
    assert flags == ("0", "0", "0")


def fake_launchctl(tmp_path: Path, script_body: str) -> str:
    p = tmp_path / "launchctl"
    p.write_text("#!/bin/zsh\n" + script_body)
    p.chmod(0o755)
    return str(p)


def install_env(tmp_path: Path, launchctl: str, sudo_rc: int) -> tuple[Path, dict]:
    """An app installed at SHA for `install-mini.sh SHA --agents worker --launchd-only ...`."""
    app = tmp_path / "app"
    (app / "app" / "launchd" / "mini").mkdir(parents=True)
    (app / "app" / "ops").mkdir()
    (app / "app" / ".installed-commit").write_text("a" * 40 + "\n")
    shutil.copy(WORKER_PLIST, app / "app/launchd/mini/")
    shutil.copy(ROOT / "ops/harbor-maintenance", app / "app/ops/harbor-maintenance")
    exe = tmp_path / "exe"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    return app, {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "AH_HOME": str(tmp_path),
        "AH_APP": str(app),
        "AH_PY": str(exe),
        "AH_CLAUDE": str(exe),
        "AH_UV": str(exe),
        "AH_LAUNCHCTL": launchctl,
        "AH_LAUNCH_AGENTS": str(tmp_path / "LA"),
        "AH_EXPECT_USER": subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip(),
        "AH_SELFHEAL_DIR": str(tmp_path / "selfheal"),
        **fake_sudo(tmp_path, sudo_rc),
    }


@macos
def test_install_enable_dev_with_accept_end_to_end(tmp_path):
    """`AGENTS="worker --launchd-only --enable-dev --accept-harbor-sudo"` while sudo works: PASS,
    warning printed, installed worker plist has coding 1 and accept 1."""
    s = tmp_path / "ld"
    s.mkdir()
    lc = fake_launchctl(
        tmp_path,
        f"""S={s}
case $1 in
  print) [[ $2 == gui/* && $2 != */*/* ]] && exit 0; [[ -e $S/${{2:t}} ]] || exit 113
         print "	state = running"; print "	pid = 4242" ;;
  bootout) rm -f $S/${{2:t}} ;;
  bootstrap) : > $S/$(/usr/libexec/PlistBuddy -c 'Print :Label' $3) ;;
  *) exit 0 ;;
esac
""",
    )
    app, env = install_env(tmp_path, lc, sudo_rc=0)
    cmd = ["/bin/zsh", str(INSTALL), "a" * 40, "--agents", "worker", "--launchd-only", "--enable-dev"]
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1 and "FAIL  [a-coding] --enable-dev refused" in r.stdout  # no switch
    r = subprocess.run(cmd + ["--accept-harbor-sudo"], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING coding ON with the temporary sudoers rule" in r.stdout
    assert "PASS  [l-worker] worker running" in r.stdout
    e = plistlib.loads((tmp_path / "LA/com.agentharbor.worker.plist").read_bytes())["EnvironmentVariables"]
    flags = (e["HARBOR_DEV_ENABLED"], e["HARBOR_REVIEW_ENABLED"], e["HARBOR_ACCEPT_HARBOR_SUDO"])
    assert flags == ("1", "1", "1")
    assert re.search(r"^\s*(i|code|ok)=", r.stdout, re.M) is None  # no stray local dumps
    # the switch alone is a usage error
    r = subprocess.run(
        ["/bin/zsh", str(INSTALL), "a" * 40, "--agents", "worker", "--launchd-only", "--accept-harbor-sudo"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r.returncode == 1 and "only goes with --enable-dev" in r.stdout
    # --disable-dev clears both remembered files
    r = subprocess.run(
        ["/bin/zsh", str(INSTALL), "a" * 40, "--agents", "worker", "--launchd-only", "--disable-dev"],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert r.returncode == 0 and not list((app / "config").glob("coding-*"))


# ---- installer: tcc-watch first run and the stray `i=1` ---------------------------------------------


def tcc_launchctl(tmp_path: Path, states: list[str]) -> str:
    """print returns the next of `states` per call ('running', 'exit0', 'exit1'), then the last."""
    lines = {
        "running": 'print "	state = running"; print "	runs = 1"; print "	last exit code = (never exited)"',
        "exit0": 'print "	state = not running"; print "	runs = 1"; print "	last exit code = 0"',
        "exit1": 'print "	state = not running"; print "	runs = 1"; print "	last exit code = 1"',
    }
    cases = "\n".join(f"  {i}) {lines[st]} ;;" for i, st in enumerate(states))
    return fake_launchctl(
        tmp_path,
        f"""n=$(cat {tmp_path}/n 2>/dev/null || print 0); print $(( n + 1 )) > {tmp_path}/n
(( n >= {len(states)} )) && n={len(states) - 1}
case $n in
{cases}
esac
""",
    )


@pytest.mark.parametrize(
    ("states", "wait", "rc", "needle"),
    [
        (["running"] * 3 + ["exit0"], "120", 0, "tcc-watch ran: exit 0"),
        (["running"], "2", 0, "still running after 2 s"),  # the ~80 s first run: accepted
        (["running", "exit1"], "120", 1, "last exit code 1"),
    ],
)
def test_tcc_first_run_waits_and_accepts_running(tmp_path, states, wait, rc, needle):
    env = {"AH_LAUNCHCTL": tcc_launchctl(tmp_path, states), "AH_TCC_WAIT": wait, "AH_APP": str(tmp_path)}
    r = lib("tcc_first_run", "com.agentharbor.tcc-watch", env=env)
    assert r.returncode == rc and needle in r.stdout, r.stdout + r.stderr


def test_tcc_wait_default_is_120_s():
    assert "TCC_WAIT=${AH_TCC_WAIT:-120}" in INSTALL.read_text()


def test_main_declares_each_local_once():
    """zsh prints `name=value` when `local name` re-declares a local of the same function: the
    stray `i=1` of the 2026-10-27 deploy. Every plain `local` in main() must name new variables."""
    text = INSTALL.read_text()
    body = text[text.index("main(){") : text.index("if [[ ${AH_INSTALL_LIB_ONLY:-} != 1 ]]")]
    seen: set[str] = set()
    again = []
    for line in body.splitlines():
        m = re.match(r"\s*local(?:\s+-\w+)*\s+(.*)", line)
        if not m:
            continue
        for word in m.group(1).split():
            name = word.split("=")[0]
            if not re.fullmatch(r"[A-Za-z_]\w*", name):
                continue
            if "=" not in word and name in seen:  # bare re-declaration: prints its value
                again.append(name)
            seen.add(name)
    assert again == []
