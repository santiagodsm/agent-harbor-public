"""Task 0123: render the MacBook worker LaunchAgent from `launchd/com.agentharbor.worker.plist`.

The template's HARBOR_CLAUDE_BIN is `__HOME__/.local/share/claude/versions/__PINNED_CLAUDE_VERSION__`,
filled from `config.PINNED_CLAUDE_VERSION` (the same constant the mini worker checks). The old
`~/.local/bin/claude` is a symlink that follows the person's own Claude Code auto-updates (Inky ran
2.1.314 against the 2.1.311 pin on 10-30 and refused every review), so a re-render keeps the pin.

`agent-harbor worker-plist --home H --coordinator-url U --agent-name N [--pinned V] [--template P]`
prints the plist; installing it (plutil/cp, bootout, bootstrap) stays a manual step
(the design notes). Nothing here writes a file or touches launchd.
"""

from __future__ import annotations

import plistlib
import re
from pathlib import Path

from agent_harbor.config import PINNED_CLAUDE_VERSION

TEMPLATE = Path(__file__).resolve().parents[3] / "launchd" / "com.agentharbor.worker.plist"
PLACEHOLDERS = ("__HOME__", "__COORDINATOR_URL__", "__AGENT_NAME__", "__PINNED_CLAUDE_VERSION__")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def claude_bin(home: str, pinned: str = PINNED_CLAUDE_VERSION) -> str:
    """The pinned Claude Code binary (a versioned file, never the auto-updated symlink)."""
    return f"{home.rstrip('/')}/.local/share/claude/versions/{pinned}"


def render(
    home: str,
    coordinator_url: str,
    agent_name: str,
    pinned: str = PINNED_CLAUDE_VERSION,
    template: Path | None = None,
) -> str:
    if not home.startswith("/") or "__" in home:
        raise ValueError("home must be an absolute path")
    if not _VERSION_RE.fullmatch(pinned or ""):
        raise ValueError(f"bad pinned version {pinned!r}")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", agent_name or ""):
        raise ValueError(f"bad agent name {agent_name!r}")
    if not re.fullmatch(r"https?://[A-Za-z0-9.:\[\]-]+", coordinator_url or ""):
        raise ValueError(f"bad coordinator url {coordinator_url!r}")
    text = Path(template or TEMPLATE).read_text()
    out = (
        text.replace("__PINNED_CLAUDE_VERSION__", pinned)
        .replace("__HOME__", home.rstrip("/"))
        .replace("__COORDINATOR_URL__", coordinator_url)
        .replace("__AGENT_NAME__", agent_name)
    )
    body = out.split("-->", 1)[-1]
    left = [p for p in PLACEHOLDERS if p in body]
    if left:
        raise ValueError(f"placeholders left: {left}")
    plistlib.loads(out.encode())  # well-formed or raise
    return out


LABEL = "com.agentharbor.worker"


def installed_plist(app_home: Path) -> Path:
    """The worker LaunchAgent of the user that owns `app_home` (~/agent-harbor on the mini)."""
    return Path(app_home).parent / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def pin_warnings(plist_path: Path, pinned: str = PINNED_CLAUDE_VERSION) -> list[str]:
    """Task 0123 review: what check-config warns about. Nothing when there is no worker plist here.
    Read-only (one plist read, two stats)."""
    p = Path(plist_path)
    if not p.is_file():
        return []
    try:
        env = plistlib.loads(p.read_bytes()).get("EnvironmentVariables") or {}
    except Exception as e:  # noqa: BLE001 - a broken plist is itself worth a warning
        return [f"worker plist {p} unreadable ({type(e).__name__})"]
    out = []
    pin = str(env.get("HARBOR_PINNED_CLAUDE_VERSION") or pinned).strip()
    binp = str(env.get("HARBOR_CLAUDE_BIN") or "")
    if not binp:
        return [f"worker plist {p} sets no HARBOR_CLAUDE_BIN"]
    if not Path(binp).exists():
        out.append(f"HARBOR_CLAUDE_BIN {binp} (worker plist) does not exist; the worker refuses model runs")
    m = re.search(r"/versions/([^/]+)$", binp)
    if m and m.group(1) != pin:
        out.append(f"HARBOR_CLAUDE_BIN points at {m.group(1)}, but the pin is {pin}")
    return out


def cli(args) -> int:
    try:
        print(
            render(
                args.home,
                args.coordinator_url,
                args.agent_name,
                args.pinned or PINNED_CLAUDE_VERSION,
                Path(args.template) if args.template else None,
            ),
            end="",
        )
    except (OSError, ValueError) as e:
        print(f"FAIL  {e}")
        return 1
    return 0
