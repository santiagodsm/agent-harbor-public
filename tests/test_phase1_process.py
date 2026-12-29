"""Coordinator process plumbing: API server on a loopback socket, clean stop, log redaction, config."""

from __future__ import annotations

import asyncio
import logging
import socket

import httpx
import pytest
from capabilities import can_use_loopback, needs
from phase1_helpers import MINI_TOKEN, Harness

from agent_harbor.config import (
    ConfigError,
    CoordinatorConfig,
    coordinator_secrets,
    parse_env_file,
    read_secrets_env,
)
from agent_harbor.coordinator.main import serve_api
from agent_harbor.redact import RedactingFormatter


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@needs(can_use_loopback(), "loopback TCP")
async def test_api_serves_on_loopback_and_stops(tmp_path):
    h = Harness(tmp_path)
    port, stop = free_port(), asyncio.Event()
    server = asyncio.create_task(serve_api(h.app, "127.0.0.1", port, stop))
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
        for _ in range(50):
            try:
                r = await c.get("/healthz")
                break
            except httpx.ConnectError:
                await asyncio.sleep(0.05)
        assert r.json() == {"ok": True, "incidents": 1, "engine_tick_age_s": None}
        assert (await c.post("/v1/lease/next")).status_code == 401
        r = await c.post(
            "/v1/register", json={"protocol_version": 1}, headers={"Authorization": f"Bearer {MINI_TOKEN}"}
        )
        assert r.json()["agent_id"] == "mini-worker"
    stop.set()
    await asyncio.wait_for(server, 10)


def test_redacting_formatter_masks_secrets(caplog):
    secret = "Q" * 40
    logger = logging.getLogger("redact-test")
    handler = logging.Handler()
    seen = []
    fmt = RedactingFormatter([secret], "%(message)s")
    handler.emit = lambda rec: seen.append(fmt.format(rec))
    logger.addHandler(handler)
    logger.warning("POST https://api.telegram.org/bot%s/getUpdates", secret)
    logger.removeHandler(handler)
    assert seen == ["POST https://api.telegram.org/bot[REDACTED]/getUpdates"]


def test_secrets_env_parsing_and_permissions(tmp_path):
    f = tmp_path / "secrets.env"
    f.write_text("# c\nTELEGRAM_BOT_TOKEN=abc\nexport COORDINATOR_API_TOKEN_MINI_WORKER='%s'\n" % ("c" * 64))
    f.chmod(0o644)
    with pytest.raises(ConfigError, match="0600"):
        read_secrets_env(f)
    f.chmod(0o600)
    s = coordinator_secrets(read_secrets_env(f))
    assert s.telegram_token == "abc" and s.worker_tokens == {"c" * 64: "mini-worker"}
    assert parse_env_file('A=1\nB\n C = "x y" ') == {"A": "1", "C": "x y"}
    with pytest.raises(ConfigError, match="too short"):
        coordinator_secrets({"TELEGRAM_BOT_TOKEN": "t", "COORDINATOR_API_TOKEN_MACBOOK_WORKER": "short"})
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        coordinator_secrets({})


def test_api_bind_and_source_allowlist_config():
    # WP4: bind every IPv4 interface; admission is the app-level source allowlist + token
    cfg = CoordinatorConfig()
    assert cfg.bind_hosts == ("0.0.0.0",)
    assert cfg.allowed_sources == ("127.0.0.0/8", "192.168.4.0/22", "100.64.0.0/10")
    with pytest.raises(ConfigError):
        CoordinatorConfig.from_env({"HARBOR_BIND_HOSTS": "::"})
    with pytest.raises(ConfigError):
        CoordinatorConfig.from_env({"HARBOR_LAN_SUBNETS": "0.0.0.0/0"})
    assert CoordinatorConfig.from_env({"HARBOR_LAN_SUBNETS": "10.0.0.0/24"}).lan_subnets == ("10.0.0.0/24",)


def test_launchd_plists_and_install_script():
    import plistlib
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    # WP1 (2026-10-26): every mini job is a miniowner LaunchAgent on the granted venv Python
    mini = root / "launchd" / "mini"
    labels = sorted(p.stem for p in mini.glob("*.plist"))
    assert labels == ["com.agentharbor.backup",
                      "com.agentharbor.chat",  # task 0130: Shelly's chat lane
                      "com.agentharbor.coordinator",
                      "com.agentharbor.files",  # W5: file only, installed by W11 (night 2)
                      "com.agentharbor.tcc-watch",
                      "com.agentharbor.transcribe",  # W12: own venv with the `transcribe` extra
                      "com.agentharbor.worker"]
    venv_py = "/Users/miniowner/agent-harbor/venv/bin/python"
    for label in labels:
        p = plistlib.loads((mini / f"{label}.plist").read_bytes())
        assert p["Label"] == label and "UserName" not in p and "GroupName" not in p
        env = p["EnvironmentVariables"]
        assert env["DISABLE_AUTOUPDATER"] == "1"
        if label == "com.agentharbor.transcribe":  # W12: mlx/torch never land in the main venv
            assert p["ProgramArguments"][0] == "/Users/miniowner/agent-harbor/venv-transcribe/bin/python"
            assert env["PATH"].split(":")[0] == "/Users/miniowner/agent-harbor/venv-transcribe/bin"
        else:
            assert p["ProgramArguments"][0] == venv_py
            assert env["PATH"].split(":")[:2] == ["/Users/miniowner/.local/bin",
                                                  "/Users/miniowner/agent-harbor/venv/bin"]
        assert not env["TMPDIR"].startswith("/Volumes") and not env["UV_CACHE_DIR"].startswith("/Volumes")
        assert p["StandardErrorPath"].startswith("/Users/miniowner/agent-harbor/logs/")
        assert "/Users/harbor" not in (mini / f"{label}.plist").read_text().split("-->")[1]
    coord = plistlib.loads((mini / "com.agentharbor.coordinator.plist").read_bytes())
    assert coord["KeepAlive"] is True
    assert coord["ProgramArguments"][1:] == ["-m", "agent_harbor.cli", "coordinator"]
    assert coord["EnvironmentVariables"]["HARBOR_HOME"] == "/Users/miniowner/agent-harbor"
    backup = plistlib.loads((mini / "com.agentharbor.backup.plist").read_bytes())
    assert backup["ProgramArguments"][2:] == [
        "/Users/miniowner/agent-harbor/bin/harbor-fda-run", "/bin/zsh",
        "/Users/miniowner/agent-harbor/bin/harbor-backup-nightly"]  # child of the granted python
    assert backup["StartCalendarInterval"] == {"Hour": 3, "Minute": 15}
    for old in ("com.agentharbor.coordinator", "com.agentharbor.backup", "com.agentharbor.watchdog-mini"):
        assert not (root / "launchd" / f"{old}.plist").exists()  # harbor LaunchDaemons retired
    worker = plistlib.loads((root / "launchd" / "com.agentharbor.worker.plist").read_bytes())
    assert worker["ProgramArguments"][-1] == "worker" and "UserName" not in worker
    # matches the live installs (2026-10-25): worker-venv, one log, Tailscale CLI mode
    assert worker["ProgramArguments"][0] == "__HOME__/agent-system/worker-venv/bin/agent-harbor"
    wenv = worker["EnvironmentVariables"]
    assert wenv["TAILSCALE_BE_CLI"] == "1"  # else the route guard fails closed under launchd
    assert wenv["HARBOR_COORDINATOR_URL"] == "__COORDINATOR_URL__"
    # task 0123: the versioned binary of the pin, never the auto-updated ~/.local/bin/claude
    assert wenv["HARBOR_CLAUDE_BIN"] == "__HOME__/.local/share/claude/versions/__PINNED_CLAUDE_VERSION__"
    assert wenv["HARBOR_AGENT_NAME"] == "__AGENT_NAME__" and wenv["DISABLE_AUTOUPDATER"] == "1"
    mw = plistlib.loads((mini / "com.agentharbor.worker.plist").read_bytes())["EnvironmentVariables"]
    assert mw["HARBOR_AGENT_NAME"] == "shelly" and mw["DISABLE_AUTOUPDATER"] == "1"
    # task 0064: ~/Documents/Projects is the mini's second root
    assert mw["HARBOR_PROJECTS_ROOTS"] == "/Volumes/HomeData/Projects:/Users/miniowner/Documents/Projects"
    assert (
        worker["StandardOutPath"] == worker["StandardErrorPath"] == ("__HOME__/agent-system/logs/worker.log")
    )
    assert worker["KeepAlive"] is True and worker["RunAtLoad"] is True
    script = root / "scripts" / "install-mini.sh"
    subprocess.run(["/bin/zsh", "-n", str(script)], check=True)
    text = script.read_text()
    assert "openssl rand -hex 32" in text and "set -x" not in text
    assert "echo $" not in text  # never echoes a variable that could hold a token
