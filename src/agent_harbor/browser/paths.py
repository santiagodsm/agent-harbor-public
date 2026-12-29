"""Where the browser keeps its files (the design notes, 5, 6.1, 9; task 0107 B1).

Everything lives under the app home on the INTERNAL disk (`HARBOR_HOME`, default
`~/agent-harbor`), never on HomeData (design 5: Chromium holds no Full Disk Access and its file
calls cannot be bounded by `homedata_io`):

    <home>/run/browser/            host.pid, host.sock, host.lock, start-*.json, spec-*.json (0700)
    <home>/data/browser/profiles/<key>/      one Chromium user data dir per person (0700)
    <home>/data/browser/throwaway/<n>/       throwaway profiles (deleted after the run)
    <home>/data/browser/shots/<person>/<task>/   the agent's screenshots (7 days)
    <home>/browsers/               PLAYWRIGHT_BROWSERS_PATH (Chromium, installed by install-mini.sh)
    <home>/config/browser-ports.json         the 6.1 port lists and the recorded choice
"""

from __future__ import annotations

import os
from pathlib import Path

EXTERNAL_PREFIX = "/Volumes/"


def home(env=None) -> Path:
    env = os.environ if env is None else env
    h = env.get("HARBOR_HOME")
    return Path(h) if h else Path.home() / "agent-harbor"


def run_dir(h: Path) -> Path:
    return Path(h) / "run" / "browser"


def data_dir(h: Path) -> Path:
    return Path(h) / "data" / "browser"


def profiles_dir(h: Path) -> Path:
    return data_dir(h) / "profiles"


def throwaway_dir(h: Path) -> Path:
    return data_dir(h) / "throwaway"


def shots_dir(h: Path) -> Path:
    return data_dir(h) / "shots"


def downloads_dir(h: Path) -> Path:
    return data_dir(h) / "downloads"


def browsers_dir(h: Path) -> Path:
    return Path(h) / "browsers"


def ports_file(h: Path) -> Path:
    return Path(h) / "config" / "browser-ports.json"


def recorded(path: Path) -> dict:
    """The recorded choice {"https": n, "backend": n, "host": tailnet name, "at": iso} or {} (B3
    builds the viewer URL from it). A plain file read: the coordinator may call it (Rule 1)."""
    import json

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    c = data.get("chosen") if isinstance(data, dict) else None
    return dict(c) if isinstance(c, dict) else {}


def connectors_file(h: Path) -> Path:
    return Path(h) / "config" / "engine-connectors.json"


def db_file(h: Path) -> Path:
    return Path(h) / "data" / "agent.sqlite"


def logs_dir(h: Path) -> Path:
    return Path(h) / "logs"


def on_external_volume(p: Path) -> bool:
    """True when the path (resolved as far as it exists) is under /Volumes (HomeData or any other
    external drive). The browser refuses such paths outright (design 5, storage split)."""
    try:
        r = str(Path(p).resolve(strict=False))
    except OSError:
        r = str(p)
    return r.startswith(EXTERNAL_PREFIX) or str(p).startswith(EXTERNAL_PREFIX)


def private_dir(p: Path) -> Path:
    """mkdir -p with 0700 on every level we create, refusing a symlink and any external volume."""
    p = Path(p)
    if on_external_volume(p):
        raise ValueError(f"{p}: browser files never go on an external volume")
    if p.is_symlink():
        raise ValueError(f"{p} is a symlink")
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(p, 0o700)
    return p
