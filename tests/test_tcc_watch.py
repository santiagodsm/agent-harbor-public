"""WP1: ops/harbor-tcc-watch (read-only TCC prompt watcher): parsing, de-duplication, secrets."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from conftest import ROOT

WATCH = ROOT / "ops" / "harbor-tcc-watch"
SYS_PY = "/usr/bin/python3"  # the interpreter the LaunchAgent uses (3.9, stdlib only)
TOKEN = "tg-token-that-must-not-leak"
PUSH = "push-token-that-must-not-leak"

EVENT = {
    "timestamp": "2026-10-26 15:28:59.807910-0600",
    "eventMessage": (
        "AUTHREQ_PROMPTING: msgID=71346.6666, service=kTCCServiceSystemPolicyRemovableVolumes, "
        "subject=Sub:{/Users/miniowner/.local/share/claude/versions/2.1.310}Resp:{TCCDProcess: "
        "identifier=com.anthropic.claude-code, pid=43906, auid=501, euid=501, binary_path=/x},"
    ),
}


@pytest.fixture
def env(tmp_path):
    app = tmp_path / "app"
    (app / "config").mkdir(parents=True)
    (app / "config" / "secrets.env").write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n")
    events = tmp_path / "events.ndjson"
    events.write_text("")
    fake_log = tmp_path / "log"
    fake_log.write_text(f'#!/bin/sh\necho "$*" > {tmp_path}/log-args\ncat {events}\n')
    sec = tmp_path / "security"
    sec.write_text(f'#!/bin/sh\ncase "$3" in pushover-claude-token) echo {PUSH};; '
                   'pushover-user-key) echo user-key;; *) exit 44;; esac\n')
    curl = tmp_path / "curl"
    # records argv and stdin; answers like Pushover/Telegram, or fails when FAIL exists
    curl.write_text(
        f'#!/bin/sh\necho "$*" >> {tmp_path}/curl-argv\ncat >> {tmp_path}/curl-stdin\n'
        f'echo "----" >> {tmp_path}/curl-stdin\n'
        f'[ -e {tmp_path}/FAIL ] && exit 7\necho \'{{"status":1,"ok":true}}\'\n')
    for f in (fake_log, sec, curl):
        f.chmod(0o755)
    e = dict(os.environ, HARBOR_LOG_BIN=str(fake_log), HARBOR_SECURITY_BIN=str(sec),
             HARBOR_CURL=str(curl))
    return dict(tmp=tmp_path, app=app, events=events, env=e)


def run(env, *args):
    return subprocess.run([SYS_PY, "-I", str(WATCH), "--app-root", str(env["app"]), *args],
                          env=env["env"], capture_output=True, text=True, timeout=60)


def set_events(env, *events):
    env["events"].write_text("".join(json.dumps(e) + "\n" for e in events) + '{"count":1}\n')


def sends(env) -> int:
    p = env["tmp"] / "curl-stdin"
    return p.read_text().count("api.pushover.net") if p.exists() else 0


def test_quiet_when_no_prompts(env):
    r = run(env)
    assert r.returncode == 0 and "no TCC prompts" in r.stdout and sends(env) == 0
    args = (env["tmp"] / "log-args").read_text()
    assert "show --last 2m --style ndjson --predicate" in args and "AUTHREQ_PROMPTING" in args


def test_prompt_alerts_once_then_dedupes_until_cooldown(env):
    set_events(env, EVENT, dict(EVENT, eventMessage=EVENT["eventMessage"].replace("43906", "50000")))
    r = run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sends(env) == 1  # same service + binary, different pid: one alert
    stdin = (env["tmp"] / "curl-stdin").read_text()
    assert "priority=1" in stdin and "removable volumes" in stdin and "2.1.310" in stdin
    assert "chat_id=1000000001" in stdin and "api.telegram.org" in stdin
    # every minute the same prompt is still in the window: no new alert
    for _ in range(3):
        assert run(env).returncode == 0
    assert sends(env) == 1
    # a different binary is a new alert
    set_events(env, dict(EVENT, eventMessage=EVENT["eventMessage"].replace("2.1.310", "2.1.312")))
    run(env)
    assert sends(env) == 2
    # after the cooldown the first one alerts again
    set_events(env, EVENT)
    run(env, "--cooldown-hours", "0")
    assert sends(env) == 3
    state = env["app"] / "state" / "tcc-watch.json"
    assert oct(state.stat().st_mode & 0o777) == "0o600"


def test_failed_send_is_retried_next_run(env):
    set_events(env, EVENT)
    (env["tmp"] / "FAIL").write_text("")
    r = run(env)
    assert "alert NOT sent, will retry" in r.stdout
    set_events(env)  # the event has left the 2 minute window
    (env["tmp"] / "FAIL").unlink()
    r = run(env)
    assert "alert sent" in r.stdout


def test_secrets_never_in_argv_or_output(env):
    set_events(env, EVENT)
    r = run(env)
    argv = (env["tmp"] / "curl-argv").read_text()
    assert TOKEN not in argv and PUSH not in argv and argv.strip().endswith("-K -")
    assert TOKEN not in r.stdout + r.stderr and PUSH not in r.stdout + r.stderr
    assert TOKEN in (env["tmp"] / "curl-stdin").read_text()  # only on curl's stdin


def test_dry_run_sends_nothing_and_writes_no_state(env):
    set_events(env, EVENT)
    r = run(env, "--dry-run")
    assert "would alert" in r.stdout and sends(env) == 0
    assert not (env["app"] / "state").exists()


def test_log_failure_exits_1(env):
    (env["tmp"] / "log").write_text("#!/bin/sh\nexit 3\n")
    r = run(env)
    assert r.returncode == 1 and "log show exited 3" in r.stdout


def test_parses_under_system_python():
    subprocess.run([SYS_PY, "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read())", str(WATCH)],
                   check=True)
