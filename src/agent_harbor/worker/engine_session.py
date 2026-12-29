"""Worker side of the engine tool (W14, the design notes): what a session gets from the lease.

The coordinator puts `engine: {"ticket": ..., "act": bool}` in chat leases of the mini worker
(coordinator/engine_api.py). Here, for that one Claude process:

- env HARBOR_ENGINE_URL (the coordinator URL, loopback only) and HARBOR_ENGINE_TICKET (good only
  for that execution's engine calls while its lease is current). The worker's bearer token never
  enters the session environment.
- an act task (`act: true`, the owner's words about his matters and jobs) gets ONLY the engine and
  ask MCP tools (other catalog entries and skills are dropped) and the built-in tools removed
  with --disallowedTools (verified on 2.1.311 to remove tools under bypassPermissions,
  the design notes). Any other session never loads the engine entry without a ticket.

Fail closed: no ticket, a malformed one, or a coordinator URL that is not loopback -> no engine.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

ENGINE_ENTRY = "engine"
ACT_ENTRIES = ("engine", "ask")
# every built-in tool an act session must not have (unknown names are ignored by Claude Code)
ACT_DISALLOWED = (
    "Bash,BashOutput,KillShell,Edit,MultiEdit,Write,NotebookEdit,Read,Glob,Grep,LS,WebFetch,WebSearch,"
    "Task,Agent,TodoWrite,SlashCommand,Skill"
)
_TICKET_RE = re.compile(r"[0-9]{1,12}\.[0-9]{1,12}\.[0-9a-f]{64}")
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


def info(task: dict | None) -> dict | None:
    e = (task or {}).get("engine")
    if (
        not isinstance(e, dict)
        or not isinstance(e.get("ticket"), str)
        or not _TICKET_RE.fullmatch(e["ticket"])
    ):
        return None
    return e


def is_act(task: dict | None) -> bool:
    e = info(task)
    return bool(e and e.get("act") is True)


def _url(cfg) -> str | None:
    url = str(getattr(cfg, "coordinator_url", "") or "").rstrip("/")
    host = urlparse(url).hostname or ""
    return url if host in _LOOPBACK else None  # engine tasks run on the mini, next to the coordinator


def env(cfg, task: dict | None) -> dict[str, str]:
    e = info(task)
    url = _url(cfg)
    if e is None or url is None:
        return {}
    return {"HARBOR_ENGINE_URL": url, "HARBOR_ENGINE_TICKET": e["ticket"]}


def filter_entries(entries: list, cfg, task: dict | None) -> list:
    """Act tasks: only the engine and ask entries. Others: the engine entry only with a ticket."""
    if is_act(task):
        return [e for e in entries if e.name in ACT_ENTRIES]
    if not env(cfg, task):
        return [e for e in entries if e.name != ENGINE_ENTRY]
    return entries


def extra_argv(task: dict | None) -> list[str]:
    return ["--disallowedTools", ACT_DISALLOWED] if is_act(task) else []
