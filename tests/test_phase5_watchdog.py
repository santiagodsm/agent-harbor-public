"""Phase 5 watchdog (ops/harbor-watchdog): offline, fakes only, no network or real launchctl."""

from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import time
import urllib.error

import pytest
from conftest import PY, ROOT

WATCHDOG = ROOT / "ops" / "harbor-watchdog"
TOKEN = "aTOKENfakevalue1234567890abcd"
USERKEY = "uUSERfakevalue1234567890abcd"
HOUR = 3600.0


def load():
    loader = importlib.machinery.SourceFileLoader("harbor_watchdog", str(WATCHDOG))
    spec = importlib.util.spec_from_loader("harbor_watchdog", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


wd = load()


def stamp_name(epoch: float) -> str:
    return time.strftime("agent-harbor-%Y%m%d-%H%M.dmg", time.localtime(epoch))


class FakeStat:
    def __init__(self, mode=0o100600, uid=501):
        self.st_mode, self.st_uid = mode, uid


class FakeProbes(wd.Probes):
    """Every probe answers from attributes; anything not faked fails loudly."""

    def __init__(self, now=1_800_000_000.0):
        self.t = now
        self.http = {}  # url -> (status, body) or Exception
        self.http_calls = []
        self.tcp = True
        self.executables = set()
        self.dirs = set()
        self.mounts = set()
        self.listings = {}
        self.texts = {}
        self.disk = {}
        self.stats = {}
        self.commands = {}  # argv[0] basename -> (rc, out)
        self.runs = []  # (argv, env, input)
        self.my_uid = 501

    def now(self):
        return self.t

    def http_get(self, url, timeout):
        self.http_calls.append(url)
        v = self.http.get(url, urllib.error.URLError("connection refused"))
        if isinstance(v, Exception):
            raise v
        return v

    def tcp_connect(self, host, port, timeout):
        return self.tcp

    def run(self, argv, timeout, env=None, input_bytes=None):
        self.runs.append((list(argv), env, input_bytes))
        key = os.path.basename(argv[0])
        v = self.commands.get(key, (None, "not faked"))
        return v(argv) if callable(v) else v

    def isdir(self, path):
        return path in self.dirs

    def ismount(self, path):
        return path in self.mounts

    def is_executable(self, path):
        return path in self.executables

    def listdir(self, path):
        if path not in self.listings:
            raise FileNotFoundError(2, "No such file or directory", path)
        return list(self.listings[path])

    def read_text(self, path):
        if path not in self.texts:
            raise FileNotFoundError(2, "No such file or directory", path)
        return self.texts[path]

    def disk_used_percent(self, path):
        return self.disk[path]

    def uid(self):
        return self.my_uid

    def stat(self, path):
        if path not in self.stats:
            raise FileNotFoundError(2, "No such file or directory", path)
        return self.stats[path]


# The probes below still exercise every mini check path (harbor-shell, volume mount, pushover.env);
# since WP1 (2026-10-26) those are no longer the mini defaults, so the tests set them explicitly.
FULL_MINI = {
    "harbor_shell": "/Users/harbor/bin/harbor-shell",
    "volume": "/Volumes/HomeData",
    "backup_staging": "/Volumes/HomeData/agent-harbor/backup-staging",
    "disks": ["/System/Volumes/Data", "/Volumes/HomeData"],
    "pushover": {"source": "file", "env_file": "/Users/harbor/agent-system/config/pushover.env"},
}


def mini_cfg(**over):
    cfg = wd.load_config("mini")
    cfg.update(json.loads(json.dumps(FULL_MINI)))
    cfg.update(over)
    return cfg


def test_wp1_mini_defaults_never_touch_homedata_or_harbor():
    cfg = wd.load_config("mini")
    assert cfg["volume"] is None and cfg["harbor_shell"] is None
    assert cfg["backup_staging"] == "/Users/miniowner/agent-harbor/backups/outbox"
    assert all(not d.startswith("/Volumes/") for d in cfg["disks"])
    assert "/Users/harbor" not in json.dumps(cfg)
    assert cfg["pushover"]["source"] == "keychain"
    p = FakeProbes()
    p.listings[cfg["backup_staging"]] = [stamp_name(p.t - 5 * HOUR).replace(".dmg", ".tgz.enc")]
    ok, detail = wd.check_backup(cfg, p)
    assert ok, detail
    p.commands["ps"] = (0, "miniowner /Users/miniowner/agent-harbor/venv/bin/python -m "
                           "agent_harbor.cli worker\n")
    assert wd.check_worker(cfg, p)[0]


def mac_cfg(**over):
    cfg = wd.load_config("macbook")
    cfg["pull_state"] = "/fake/state/backup-pull.json"
    cfg.update(over)
    return cfg


def healthy_mini(p: FakeProbes):
    p.http["http://127.0.0.1:8740/healthz"] = (200, b'{"ok": true}')
    p.executables.add("/Users/harbor/bin/harbor-shell")
    p.commands["ps"] = (0, "root /sbin/launchd\nminiowner     /Users/miniowner/agent-system/"
                           "worker-venv/bin/python /Users/miniowner/agent-system/worker-venv/bin/"
                           "agent-harbor worker\n")
    p.dirs |= {"/Volumes/HomeData", "/System/Volumes/Data"}
    p.mounts.add("/Volumes/HomeData")
    p.listings["/Volumes/HomeData/agent-harbor/backup-staging"] = [
        stamp_name(p.t - 5 * HOUR), stamp_name(p.t - 29 * HOUR), "agent-harbor-x.sha256"]
    p.disk.update({"/Volumes/HomeData": 40.0, "/System/Volumes/Data": 55.0})
    p.stats["/Users/harbor/agent-system/config/pushover.env"] = FakeStat()
    p.texts["/Users/harbor/agent-system/config/pushover.env"] = (
        "PUSHOVER_APP_TOKEN=%s\nPUSHOVER_USER_KEY='%s'\n" % (TOKEN, USERKEY))
    p.commands["curl"] = (0, '{"status":1,"request":"x"}')
    return p


def pull_state(p, files_age_h=5.0, success_age_h=0.5, last_ok=True):
    import datetime as dt

    def iso(age):
        return dt.datetime.fromtimestamp(p.t - age * HOUR, dt.timezone.utc).isoformat()
    doc = {"version": 1, "files": {stamp_name(p.t - files_age_h * HOUR): {"status": "ok"},
                                   "agent-harbor-old.sha256": {"status": "ok"}}}
    if success_age_h is not None:
        doc["last_success"] = {"at": iso(success_age_h), "ok": True, "downloaded": 0, "failed": 0}
        doc["last_run"] = dict(doc["last_success"])
    if not last_ok:
        doc["last_run"] = {"at": iso(0.1), "ok": False, "downloaded": 0, "failed": 0,
                           "reason": "mini unreachable"}
    p.texts["/fake/state/backup-pull.json"] = json.dumps(doc)


# --- individual checks --------------------------------------------------------------------------


def test_coordinator_check_ok_and_failures():
    p = FakeProbes()
    cfg = mini_cfg()
    p.http[cfg["healthz_url"]] = (200, b'{"ok": true, "x": 1}')
    assert wd.check_coordinator(cfg, p)[0] is True
    p.http[cfg["healthz_url"]] = (200, b'{"ok": false}')
    assert wd.check_coordinator(cfg, p)[0] is False
    p.http[cfg["healthz_url"]] = (200, b"<html>")
    assert wd.check_coordinator(cfg, p)[0] is False
    del p.http[cfg["healthz_url"]]
    ok, detail = wd.check_coordinator(cfg, p)
    assert not ok and "not answering" in detail
    assert mac_cfg()["healthz_url"] == "http://100.64.0.10:8740/healthz"


def test_gateway_check_mini():
    p = FakeProbes()
    cfg = mini_cfg()
    p.executables.add(cfg["harbor_shell"])
    assert wd.check_gateway(cfg, p)[0] is True
    p.tcp = False
    assert wd.check_gateway(cfg, p) == (False, "ssh on 127.0.0.1:22 refuses connections")
    p.tcp = True
    p.executables.clear()
    assert wd.check_gateway(cfg, p)[0] is False


def test_gateway_check_macbook_uses_read_only_ls_remote():
    p = FakeProbes()
    cfg = mac_cfg()
    p.commands["git"] = (0, "abc123\tHEAD\n")
    assert wd.check_gateway(cfg, p)[0] is True
    argv, env, _ = p.runs[-1]
    assert argv == ["/usr/bin/git", "ls-remote", "harbor@mini:agent-harbor", "HEAD"]
    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"] and "IdentitiesOnly=yes" in env["GIT_SSH_COMMAND"]
    assert "agent-harbor-worker" in env["GIT_SSH_COMMAND"] and env["GIT_TERMINAL_PROMPT"] == "0"
    p.commands["git"] = (128, "")
    assert wd.check_gateway(cfg, p)[0] is False
    p.commands["git"] = (None, "TimeoutExpired")
    assert wd.check_gateway(cfg, p)[0] is False


def test_worker_check_macbook_launchctl():
    p = FakeProbes()
    cfg = mac_cfg()
    p.commands["launchctl"] = (0, "gui/501/com.agentharbor.worker = {\n\tstate = running\n"
                                  "\t\tstate = active\n}\n")
    assert wd.check_worker(cfg, p)[0] is True
    assert p.runs[-1][0] == ["/bin/launchctl", "print", "gui/501/com.agentharbor.worker"]
    p.commands["launchctl"] = (0, "gui/501/com.agentharbor.worker = {\n\tstate = not running\n}\n")
    assert wd.check_worker(cfg, p) == (False, "com.agentharbor.worker state is not")
    p.commands["launchctl"] = (113, "Could not find service")
    assert wd.check_worker(cfg, p)[0] is False


def test_worker_check_mini_ps_matches_only_the_worker_process():
    p = FakeProbes()
    cfg = mini_cfg()
    healthy_mini(p)
    assert wd.check_worker(cfg, p)[0] is True
    # a reviewer prompt or a shell mentioning the command, or the wrong user, is not the worker
    p.commands["ps"] = (0, "miniowner /Users/miniowner/.local/bin/claude -p run "
                           "worker-venv/bin/agent-harbor worker now\n"
                           "harbor /Users/miniowner/agent-system/worker-venv/bin/agent-harbor worker\n"
                           "miniowner zsh -lc git ls-remote harbor@localhost:agent-harbor\n")
    assert wd.check_worker(cfg, p) == (False, "no worker process of miniowner")
    p.commands["ps"] = (0, "miniowner /Users/miniowner/agent-system/worker-venv/bin/python3 "
                           "-m agent_harbor worker\n")
    assert wd.check_worker(cfg, p)[0] is True
    cfg["worker_user"] = "someoneelse"
    assert wd.check_worker(cfg, p)[0] is False


def test_backup_check_mini_ok_and_too_old():
    p = healthy_mini(FakeProbes())
    cfg = mini_cfg()
    ok, detail = wd.check_backup(cfg, p)
    assert ok and "5.0 h old" in detail
    p.listings[cfg["backup_staging"]] = [stamp_name(p.t - 27 * HOUR)]
    ok, detail = wd.check_backup(cfg, p)
    assert not ok and "27.0 h old" in detail and "limit 26" in detail
    p.listings[cfg["backup_staging"]] = []
    assert wd.check_backup(cfg, p)[0] is False


def test_backup_check_mini_volume_absent_fails_closed_and_creates_nothing(tmp_path):
    vol = tmp_path / "HomeData"
    cfg = mini_cfg(volume=str(vol), backup_staging=str(vol / "agent-harbor" / "backup-staging"))
    ok, detail = wd.check_backup(cfg, wd.Probes())
    assert not ok and "not mounted" in detail
    assert not vol.exists()
    vol.mkdir()  # a plain directory where the volume should be is not the volume
    ok, detail = wd.check_backup(cfg, wd.Probes())
    assert not ok and "not mounted" in detail
    assert list(vol.iterdir()) == []
    cfg["disks"] = [str(tmp_path / "Gone")]
    assert wd.check_disk(cfg, wd.Probes()) == (False, "%s is not mounted (limit 90%%)" % cfg["disks"][0])
    assert not (tmp_path / "Gone").exists()


def test_backup_check_macbook_reads_pull_state_never_icloud():
    p = FakeProbes()
    cfg = mac_cfg()
    pull_state(p, files_age_h=10)
    ok, detail = wd.check_backup(cfg, p)
    assert ok and "10.0 h old" in detail
    pull_state(p, files_age_h=30)
    assert wd.check_backup(cfg, p)[0] is False
    del p.texts[cfg["pull_state"]]
    assert wd.check_backup(cfg, p)[0] is False
    assert p.listings == {}  # nothing was listed


def test_pull_check_macbook():
    p = FakeProbes()
    cfg = mac_cfg()
    pull_state(p, success_age_h=1)
    assert wd.check_pull(cfg, p)[0] is True
    pull_state(p, success_age_h=4, last_ok=False)
    ok, detail = wd.check_pull(cfg, p)
    assert not ok and "4.0 h ago" in detail and "mini unreachable" in detail
    pull_state(p, success_age_h=None)  # legacy state file without run records
    assert wd.check_pull(cfg, p) == (False, "no successful pull recorded yet")


def test_disk_check():
    p = FakeProbes()
    cfg = mini_cfg()
    p.dirs |= set(cfg["disks"])
    p.disk.update({"/System/Volumes/Data": 50.0, "/Volumes/HomeData": 89.4})
    assert wd.check_disk(cfg, p)[0] is True
    p.disk["/Volumes/HomeData"] = 93.0
    ok, detail = wd.check_disk(cfg, p)
    assert not ok and "/Volumes/HomeData 93% used" in detail
    assert mac_cfg()["disks"] == ["/System/Volumes/Data"]


def test_crashing_probe_is_a_failed_check(capsys):
    class Boom(FakeProbes):
        def tcp_connect(self, *a):
            raise RuntimeError("x")
    cfg = mini_cfg(checks=["gateway"])
    assert wd.run_checks(cfg, Boom()) == [("gateway", False, "check crashed (RuntimeError)")]


# --- alerting -----------------------------------------------------------------------------------


class Poster:
    def __init__(self):
        self.calls = []

    def __call__(self, token, user, title, message, priority):
        self.calls.append(dict(token=token, user=user, title=title, message=message, priority=priority))
        return True


def run_wd(p, tmp_path, role="mini", poster=None, dry_run=False, config=None):
    argv = ["--role", role, "--state-dir", str(tmp_path / "state")]
    if role == "mini":
        config = dict(FULL_MINI, **(config or {}))
    if dry_run:
        argv.append("--dry-run")
    if config is not None:
        cf = tmp_path / "wd.json"
        cf.write_text(json.dumps(config))
        argv += ["--config", str(cf)]
    return wd.run(argv, probes=p, poster=poster)


def test_backup_missing_image_alerts(tmp_path, capsys):
    p = healthy_mini(FakeProbes())
    p.listings["/Volumes/HomeData/agent-harbor/backup-staging"] = [stamp_name(p.t - 27 * HOUR)]
    poster = Poster()
    assert run_wd(p, tmp_path, poster=poster) == 1
    assert len(poster.calls) == 1
    call = poster.calls[0]
    assert call["priority"] == 1 and "nightly backup" in call["message"]
    assert "27.0 h old" in call["message"] and (call["token"], call["user"]) == (TOKEN, USERKEY)


def test_watchdog_alert_path_uses_pushover_when_telegram_down(tmp_path, capsys):
    p = healthy_mini(FakeProbes())
    del p.http["http://127.0.0.1:8740/healthz"]  # coordinator (and so Telegram) is down
    poster = Poster()
    assert run_wd(p, tmp_path, poster=poster) == 1
    assert len(poster.calls) == 1
    assert "coordinator" in poster.calls[0]["message"] and poster.calls[0]["priority"] == 1
    assert p.http_calls == ["http://127.0.0.1:8740/healthz"]  # nothing else over HTTP
    assert "telegram" not in WATCHDOG.read_text().lower().replace("telegram goes through", "")


def test_default_poster_sends_tokens_on_stdin_never_argv_or_stdout(tmp_path, capsys):
    p = FakeProbes()
    pull_state(p, files_age_h=40)  # backup too old -> alert
    p.commands["security"] = lambda argv: (0, (TOKEN if argv[3] == "pushover-claude-token" else USERKEY)
                                           + "\n")
    p.commands["curl"] = (0, '{"status":1}')
    cfg = {"checks": ["backup"], "pull_state": "/fake/state/backup-pull.json"}
    assert run_wd(p, tmp_path, role="macbook", config=cfg) == 1
    out = capsys.readouterr().out
    assert "alert sent" in out
    curl = [r for r in p.runs if r[0][0] == "/usr/bin/curl"]
    assert len(curl) == 1 and curl[0][0] == ["/usr/bin/curl", "-s", "-m", "15", "-K", "-"]
    stdin = curl[0][2].decode()
    assert 'form-string = "token=%s"' % TOKEN in stdin and "user=%s" % USERKEY in stdin
    assert 'priority=1' in stdin and 'url = "https://api.pushover.net/1/messages.json"' in stdin
    for argv, _env, _in in p.runs:
        assert not any(TOKEN in a or USERKEY in a for a in argv)
    assert TOKEN not in out and USERKEY not in out
    sec = [r[0] for r in p.runs if r[0][0] == "/usr/bin/security"]
    assert sec == [["/usr/bin/security", "find-generic-password", "-s", "pushover-claude-token", "-w"],
                   ["/usr/bin/security", "find-generic-password", "-s", "pushover-user-key", "-w"]]


def test_dedupe_repeat_and_recovery(tmp_path, capsys):
    p = healthy_mini(FakeProbes())
    staging = "/Volumes/HomeData/agent-harbor/backup-staging"
    good = list(p.listings[staging])
    p.listings[staging] = [stamp_name(p.t - 30 * HOUR)]
    poster = Poster()
    assert run_wd(p, tmp_path, poster=poster) == 1
    assert len(poster.calls) == 1
    p.t += 10 * 60
    assert run_wd(p, tmp_path, poster=poster) == 1
    p.t += 5 * HOUR
    assert run_wd(p, tmp_path, poster=poster) == 1
    assert len(poster.calls) == 1  # still failing within 6 h: nothing new
    del p.http["http://127.0.0.1:8740/healthz"]  # a NEW failure is reported at once
    assert run_wd(p, tmp_path, poster=poster) == 1
    assert len(poster.calls) == 2 and "coordinator" in poster.calls[1]["message"]
    p.t += 6 * HOUR + 1
    assert run_wd(p, tmp_path, poster=poster) == 1
    assert len(poster.calls) == 3 and poster.calls[2]["title"].startswith("Agent Harbor: still failing")
    healthy_mini(p)
    p.listings[staging] = [stamp_name(p.t - HOUR)] + good
    assert run_wd(p, tmp_path, poster=poster) == 0
    assert len(poster.calls) == 4 and poster.calls[3]["priority"] == -1
    assert "recovered" in poster.calls[3]["title"]
    assert run_wd(p, tmp_path, poster=poster) == 0
    assert len(poster.calls) == 4  # one recovery message only


def test_failed_send_is_retried_next_run(tmp_path, capsys):
    p = healthy_mini(FakeProbes())
    del p.http["http://127.0.0.1:8740/healthz"]
    p.commands["curl"] = (7, "")  # network down
    assert run_wd(p, tmp_path) == 1
    assert "FAILED to send" in capsys.readouterr().out
    p.commands["curl"] = (0, '{"status":1}')
    p.t += 600
    assert run_wd(p, tmp_path) == 1
    assert len([r for r in p.runs if r[0][0] == "/usr/bin/curl"]) == 2


def test_pushover_env_with_wrong_mode_or_owner_is_refused(tmp_path, capsys):
    p = healthy_mini(FakeProbes())
    del p.http["http://127.0.0.1:8740/healthz"]
    env = "/Users/harbor/agent-system/config/pushover.env"
    p.stats[env] = FakeStat(mode=0o100644)
    poster = Poster()
    assert run_wd(p, tmp_path, poster=poster) == 1
    out = capsys.readouterr().out
    assert "alert NOT sent" in out and "must be 600" in out and poster.calls == []
    assert TOKEN not in out
    p.stats[env] = FakeStat(uid=0)
    assert run_wd(p, tmp_path, poster=poster) == 1
    assert "not owned by the running user" in capsys.readouterr().out and poster.calls == []
    # and with a real file on disk
    real = tmp_path / "pushover.env"
    real.write_text("PUSHOVER_APP_TOKEN=%s\nPUSHOVER_USER_KEY=%s\n" % (TOKEN, USERKEY))
    real.chmod(0o640)
    cfg = mini_cfg(pushover={"source": "file", "env_file": str(real)})
    with pytest.raises(wd.CredentialError) as e:
        wd.load_credentials(cfg, wd.Probes())
    assert TOKEN not in str(e.value)
    real.chmod(0o600)
    assert wd.load_credentials(cfg, wd.Probes()) == (TOKEN, USERKEY)
    real.write_text("PUSHOVER_TOKEN=%s\nPUSHOVER_USER=%s\n" % (TOKEN, USERKEY))  # post-receive names
    assert wd.load_credentials(cfg, wd.Probes()) == (TOKEN, USERKEY)
    real.write_text("PUSHOVER_APP_TOKEN=%s\n" % TOKEN)
    with pytest.raises(wd.CredentialError):
        wd.load_credentials(cfg, wd.Probes())


def test_dry_run_sends_nothing_reads_no_secret_keeps_state(tmp_path, capsys):
    p = healthy_mini(FakeProbes())
    del p.http["http://127.0.0.1:8740/healthz"]
    poster = Poster()
    assert run_wd(p, tmp_path, poster=poster, dry_run=True) == 1
    out = capsys.readouterr().out
    assert "dry-run: would send Pushover (priority 1)" in out and "coordinator" in out
    assert poster.calls == [] and p.runs == [r for r in p.runs if r[0][0] == "/bin/ps"]
    assert not (tmp_path / "state" / "watchdog-state.json").exists()


def test_overlapping_run_is_skipped(tmp_path, capsys):
    state = tmp_path / "state"
    state.mkdir()
    fd = os.open(state / "watchdog.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        poster = Poster()
        assert run_wd(FakeProbes(), tmp_path, poster=poster) == 0
        assert "in progress" in capsys.readouterr().out and poster.calls == []
    finally:
        os.close(fd)


# --- the real program under /usr/bin/python3 ----------------------------------------------------


def test_parses_under_system_python():
    r = subprocess.run([PY, "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read())", str(WATCHDOG)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert os.access(WATCHDOG, os.X_OK)


def test_subprocess_run_with_fake_curl(tmp_path):
    vol = tmp_path / "HomeData"
    staging = vol / "agent-harbor" / "backup-staging"
    staging.mkdir(parents=True)
    old = time.time() - 30 * HOUR
    (staging / stamp_name(old)).write_bytes(b"x")
    envf = tmp_path / "pushover.env"
    envf.write_text("PUSHOVER_APP_TOKEN=%s\nPUSHOVER_USER_KEY=%s\n" % (TOKEN, USERKEY))
    envf.chmod(0o600)
    rec = tmp_path / "curl-rec"
    rec.mkdir()
    curl = tmp_path / "fake-curl"
    curl.write_text("#!/bin/sh\nn=$(/bin/ls %s | /usr/bin/wc -l | /usr/bin/tr -d ' ')\n"
                    "printf '%%s\\n' \"$@\" > %s/argv.$n\n/bin/cat > %s/stdin.$n\n"
                    "echo '{\"status\":1}'\n" % (rec, rec, rec))
    curl.chmod(0o700)
    cfg = {"checks": ["backup", "disk"], "volume": str(vol), "volume_must_be_mount": False,
           "backup_staging": str(staging), "disks": [str(tmp_path)], "disk_max_used_percent": 100.01,
           "pushover": {"source": "file", "env_file": str(envf)}, "bins": {"curl": str(curl)}}
    cf = tmp_path / "wd.json"
    cf.write_text(json.dumps(cfg))

    def go(*extra, state="state"):
        return subprocess.run([PY, str(WATCHDOG), "--role", "mini", "--config", str(cf),
                               "--state-dir", str(tmp_path / state), *extra],
                              capture_output=True, text=True, timeout=60, env={"PATH": "/usr/bin:/bin"})

    r = go("--dry-run", state="dry")
    assert r.returncode == 1 and "would send" in r.stdout and list(rec.iterdir()) == []
    r = go()
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL backup:" in r.stdout and "OK   disk:" in r.stdout and "alert sent" in r.stdout
    assert TOKEN not in r.stdout + r.stderr and USERKEY not in r.stdout + r.stderr
    argv = (rec / "argv.0").read_text()
    assert TOKEN not in argv and USERKEY not in argv and argv.split() == ["-s", "-m", "15", "-K", "-"]
    assert TOKEN in (rec / "stdin.0").read_text()
    assert go().returncode == 1
    assert sorted(x.name for x in rec.iterdir()) == ["argv.0", "stdin.0"]  # deduped
    state = json.loads((tmp_path / "state" / "watchdog-state.json").read_text())
    assert state["failing"] == ["backup"] and state["alerted"] is True
    assert TOKEN not in json.dumps(state)
    # nothing created on the "volume" besides what the test made
    assert sorted(str(x.relative_to(vol)) for x in vol.rglob("*")) == [
        "agent-harbor", "agent-harbor/backup-staging", "agent-harbor/backup-staging/" + stamp_name(old)]


def test_launchd_watchdog_plists():
    import plistlib
    # WP1: the mini LaunchDaemon (as harbor) is retired; selfheal watches the mini
    assert not (ROOT / "launchd" / "com.agentharbor.watchdog-mini.plist").exists()
    for name, role, user in (("com.agentharbor.watchdog.plist", "macbook", None),):
        path = ROOT / "launchd" / name
        r = subprocess.run(["/usr/bin/plutil", "-lint", str(path)], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout
        p = plistlib.loads(path.read_bytes())
        assert p.get("UserName") == user and p["StartInterval"] == 600
        assert p["ProgramArguments"][0] == "/usr/bin/python3"
        assert p["ProgramArguments"][1].endswith("/harbor-watchdog")
        assert p["ProgramArguments"][2:] == ["--role", role]
        assert p["StandardOutPath"].endswith("/agent-system/logs/watchdog.log")
        assert p["ProcessType"] == "Background" and p["LowPriorityIO"] is True and p["Nice"] > 0
        for k in ("SoftResourceLimits", "HardResourceLimits"):
            assert p[k]["Core"] == 0 and p[k]["NumberOfFiles"] >= 256
    for rel in ("mini/com.agentharbor.coordinator", "mini/com.agentharbor.worker",
                "mini/com.agentharbor.backup", "mini/com.agentharbor.tcc-watch",
                "com.agentharbor.worker", "com.agentharbor.backup-pull"):
        p = plistlib.loads((ROOT / "launchd" / (rel + ".plist")).read_bytes())
        assert p["ProcessType"] and p["SoftResourceLimits"]["NumberOfFiles"] >= 256
        assert p["HardResourceLimits"]["NumberOfFiles"] >= p["SoftResourceLimits"]["NumberOfFiles"]
    # RLIMIT_NPROC is per user, not per job (review P5-MEDIUM): never set on any plist
    for path in sorted((ROOT / "launchd").rglob("*.plist")):
        p = plistlib.loads(path.read_bytes())
        for k in ("SoftResourceLimits", "HardResourceLimits"):
            assert "NumberOfProcesses" not in p.get(k, {}), path.name
