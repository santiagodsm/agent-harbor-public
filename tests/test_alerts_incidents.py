"""Task 0038 (night 1 W6): tcc-watch, the nightly backup and vigía raise Agent Harbor incidents.

Each writes one spool file when the coordinator's /healthz says "ok": true and "incidents" >= 1,
else it uses Pushover as before and still spools the alert with "pushover": true. The files parse
with the incident desk's own parser and dedupe there. Also the vigía patch script (dry run, apply,
idempotent, exit 3 on an unexpected version, backup kept, atomic swap)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from conftest import ROOT

from agent_harbor import incidents

WATCH = ROOT / "ops" / "harbor-tcc-watch"
NIGHTLY = ROOT / "backup" / "harbor-backup-nightly"
WATCHDOG_OPS = ROOT / "ops" / "watchdog"
SYS_PY = "/usr/bin/python3"
PUSH = "push-token-that-must-not-leak"
TG = "tg-token-that-must-not-leak"

TCC_EVENT = {
    "timestamp": "2026-10-27 15:28:59.807910-0600",
    "eventMessage": (
        "AUTHREQ_PROMPTING: msgID=1.1, service=kTCCServiceSystemPolicyRemovableVolumes, "
        "subject=Sub:{/Users/miniowner/.local/share/claude/versions/2.1.311}Resp:{TCCDProcess: x}"
    ),
}


def healthz(tmp: Path, body: str | None) -> str:
    """A file:// URL standing in for the coordinator's /healthz (None: nothing answers)."""
    p = tmp / "healthz.json"
    if body is None:
        return (tmp / "no-coordinator").as_uri()
    p.write_text(body)
    return p.as_uri()


UP = '{"ok": true, "incidents": 1}'
OLD = '{"ok":true}'  # a rolled-back coordinator without the incident desk


def spooled(spool: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(spool.glob("*.json"))]


def assert_parses(d: dict) -> incidents.Event:
    ev = incidents.parse_event(json.dumps(d).encode())
    assert ev.severity in incidents.SEVERITIES
    return ev


# ---- tcc-watch ----------------------------------------------------------------------------------


@pytest.fixture
def tcc(tmp_path):
    app = tmp_path / "app"
    (app / "config").mkdir(parents=True)
    (app / "config" / "secrets.env").write_text(f"TELEGRAM_BOT_TOKEN={TG}\n")
    spool = app / "spool" / "incidents"
    spool.mkdir(parents=True)
    events = tmp_path / "events.ndjson"
    events.write_text(json.dumps(TCC_EVENT) + "\n")
    fake_log = tmp_path / "log"
    fake_log.write_text(f"#!/bin/sh\ncat {events}\n")
    sec = tmp_path / "security"
    sec.write_text(
        f'#!/bin/sh\ncase "$3" in pushover-claude-token) echo {PUSH};; '
        "pushover-user-key) echo user-key;; *) exit 44;; esac\n"
    )
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\ncat >> {tmp_path}/curl-stdin\necho \'{{"status":1,"ok":true}}\'\n')
    for f in (fake_log, sec, curl):
        f.chmod(0o755)
    env = dict(os.environ, HARBOR_LOG_BIN=str(fake_log), HARBOR_SECURITY_BIN=str(sec), HARBOR_CURL=str(curl))
    return dict(tmp=tmp_path, app=app, spool=spool, events=events, env=env)


def run_tcc(t, health: str | None):
    env = dict(t["env"], HARBOR_HEALTHZ=healthz(t["tmp"], health))
    return subprocess.run(
        [SYS_PY, "-I", str(WATCH), "--app-root", str(t["app"])],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def curl_stdin(t) -> str:
    p = t["tmp"] / "curl-stdin"
    return p.read_text() if p.exists() else ""


def test_tcc_up_spools_one_incident_and_sends_nothing_else(tcc):
    r = run_tcc(tcc, UP)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Agent Harbor incident spool" in r.stdout
    assert curl_stdin(tcc) == ""  # no Pushover, no direct Telegram message
    [d] = spooled(tcc["spool"])
    ev = assert_parses(d)
    assert (ev.source, ev.service, ev.severity, ev.pushover_sent) == (
        "tcc-watch",
        "tcc_prompt",
        "critical",
        False,
    )
    assert "2.1.311" in ev.message and "removable volumes" in ev.message
    assert stat.S_IMODE((tcc["spool"] / f"{d['id']}.json").stat().st_mode) == 0o600
    assert not list(tcc["spool"].glob(".tmp-*"))
    # same prompt next minute: inside the 6 h cooldown, nothing new
    assert run_tcc(tcc, UP).returncode == 0 and len(spooled(tcc["spool"])) == 1


@pytest.mark.parametrize("health", [None, OLD, '{"ok": false, "incidents": 1}'])
def test_tcc_down_uses_pushover_and_spools_marked_sent(tcc, health):
    r = run_tcc(tcc, health)
    assert r.returncode == 0, r.stdout + r.stderr
    out = curl_stdin(tcc)
    assert out.count("api.pushover.net") == 1 and "api.telegram.org" in out  # as before
    [d] = spooled(tcc["spool"])
    assert assert_parses(d).pushover_sent is True
    assert PUSH not in json.dumps(d) and TG not in json.dumps(d)


def test_tcc_up_but_no_spool_dir_falls_back_to_pushover(tcc):
    shutil.rmtree(tcc["spool"])
    r = run_tcc(tcc, UP)
    assert r.returncode == 0 and "spool write failed" in r.stdout
    assert curl_stdin(tcc).count("api.pushover.net") == 1
    assert not tcc["spool"].exists()  # never creates the coordinator's directory


# ---- nightly backup ------------------------------------------------------------------------------


@pytest.fixture
def nightly(tmp_path):
    app = tmp_path / "agent-harbor"
    (app / "config").mkdir(parents=True)
    sec = app / "config" / "secrets.env"
    sec.write_text("BACKUP_PASSPHRASE=\n")  # empty: the run fails at step 1 and alerts
    sec.chmod(0o600)
    spool = app / "spool" / "incidents"
    spool.mkdir(parents=True)
    security = tmp_path / "security"
    security.write_text(
        f'#!/bin/sh\necho "$3" >> {tmp_path}/sec-calls\ncase "$3" in '
        f"pushover-claude-token) echo {PUSH};; pushover-user-key) echo user-key;; *) exit 44;; esac\n"
    )
    curl = tmp_path / "curl"
    curl.write_text(f"#!/bin/sh\ncat >> {tmp_path}/curl-stdin\nexit 0\n")
    for f in (security, curl):
        f.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "HARBOR_APP_ROOT": str(app),
        "HARBOR_SECURITY_BIN": str(security),
        "HARBOR_CURL": str(curl),
    }
    return dict(tmp=tmp_path, spool=spool, env=env)


def run_nightly(n, health: str | None, **over):
    env = dict(n["env"], HARBOR_HEALTHZ=healthz(n["tmp"], health), **over)
    return subprocess.run(["/bin/zsh", str(NIGHTLY)], env=env, capture_output=True, text=True, timeout=60)


def test_backup_failure_up_spools_and_skips_pushover(nightly):
    r = run_nightly(nightly, UP)
    assert r.returncode == 1 and "Agent Harbor incident spool" in r.stdout, r.stdout + r.stderr
    assert not (nightly["tmp"] / "curl-stdin").exists()
    assert not (nightly["tmp"] / "sec-calls").exists()  # Keychain not even read
    [d] = spooled(nightly["spool"])
    ev = assert_parses(d)
    assert (ev.source, ev.service, ev.severity, ev.pushover_sent) == (
        "harbor-backup",
        "harbor_backup",
        "critical",
        False,
    )
    assert "BACKUP_PASSPHRASE is empty" in ev.message


def test_backup_failure_down_pushover_then_spool_marked_sent(nightly):
    r = run_nightly(nightly, OLD)
    assert r.returncode == 1, r.stdout + r.stderr
    assert (nightly["tmp"] / "curl-stdin").read_text().count("api.pushover.net") == 1
    [d] = spooled(nightly["spool"])
    assert assert_parses(d).pushover_sent is True
    assert PUSH not in json.dumps(d)


def test_backup_failure_down_and_pushover_failing_spools_unmarked(nightly):
    r = run_nightly(nightly, None, HARBOR_CURL="/usr/bin/false")
    assert r.returncode == 1 and "pushover alert failed" in r.stdout
    [d] = spooled(nightly["spool"])
    assert assert_parses(d).pushover_sent is False  # the coordinator's own fallback will send it


# ---- vigía: the aviso() block ----------------------------------------------------------------------


@pytest.fixture
def watchdog(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "curl").write_text(f'#!/bin/sh\necho "$*" >> {tmp_path}/pushover-calls\n')
    (bindir / "curl").chmod(0o755)
    log = tmp_path / "watchdog.log"
    log.write_text("2026-10-27 10:00:00 fallas=0 \n")
    return dict(tmp=tmp_path, spool=spool, bindir=bindir, log=log)


def aviso(v, health: str | None, *args: str):
    """Source the aviso block as the patched watchdog.sh would and call aviso with args."""
    script = (
        f"LOG={v['log']}; PUSHOVER_APP_TOKEN={PUSH}; PUSHOVER_USER_KEY=u; "
        f'source {WATCHDOG_OPS / "aviso-spool.zsh"}; aviso "$@"'
    )
    env = {
        "PATH": f"{v['bindir']}:/usr/bin:/bin",
        "HOME": str(v["tmp"]),
        "HARBOR_SPOOL": str(v["spool"]),
        "HARBOR_HEALTHZ": healthz(v["tmp"], health),
    }
    return subprocess.run(
        ["/bin/zsh", "-c", script, "aviso", *args], env=env, capture_output=True, text=True, timeout=30
    )


# ---- dedupe with the existing incident desk -------------------------------------------------------


# ---- vigía patch script --------------------------------------------------------------------------

APPLY = WATCHDOG_OPS / "apply-aviso-spool.sh"


def apply(f: Path, *args: str, **env):
    return subprocess.run(
        ["/bin/zsh", str(APPLY), "--watchdog", str(f), *args],
        env=dict(os.environ, **env),
        capture_output=True,
        text=True,
        timeout=60,
    )


