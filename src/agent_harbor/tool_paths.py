"""Where the shipped catalog and the personal agent tools live (plain paths, no worker code).
Shared by worker/catalog.py, worker/personal_tools.py and replan's "is it already there" checks on
the coordinator (integration 0117 I2 fix h: the coordinator no longer imports the worker for it)."""

from __future__ import annotations

from pathlib import Path

_PKG = Path(__file__).resolve().parent  # src/agent_harbor (or the installed package)


def catalog_root() -> Path | None:
    """The catalog shipped with the code: the copy packaged into the installed app
    (agent_harbor/catalog_data, see pyproject force-include), else the source checkout's root."""
    pkg = _PKG / "catalog_data"
    if (pkg / "tools").is_dir() or (pkg / "skills").is_dir():
        return pkg
    src = _PKG.parents[1]
    if (src / "tools").is_dir() or (src / "skills").is_dir():
        return src
    return None


def personal_root() -> Path:
    home = Path.home()
    if (home / "agent-harbor" / "app").is_dir():  # the mini's app dir (CLAUDE.md, runtime user)
        return home / "agent-harbor" / "agent-tools"
    return home / "agent-system" / "agent-tools"


def agent_dir(root: Path, agent: str) -> Path:
    """`family:andy` -> <root>/family-andy."""
    return Path(root) / agent.replace(":", "-")
