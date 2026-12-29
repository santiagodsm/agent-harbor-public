"""Agent registry: chat identity (name, emoji, machine) and routing hints per worker identity.

The data lives in ``agents.json`` next to this module, so a new agent (e.g. a family agent) is a
registry entry plus its API token key in ``config.WORKER_TOKEN_KEYS``; no display or routing code
changes. Identity itself is still the token the worker authenticated with, never a name a model
or a message produced: this module only decides how an already-authenticated agent is shown and
which agent a chat message is addressed to.

Task 0081 (A4a, design 7.3): agents.json holds the DEFAULT name, emoji and role. The effective
ones come from settings (`agent.<id>.name|emoji|role`, `coordinator.name|emoji`) through an override
source that `awareness/settings.py` installs at coordinator start (`set_override_source`); it
refreshes when a change is applied, so a rename needs no restart. `agent_id`, the worker token,
the slash command (/mini) and `base_name` (the engine caller, e.g. 'shelly') never change with a
name. A renamed agent keeps every old alias and name and gets the new name as an alias.

Pure data + pure functions; imports nothing from the rest of agent_harbor (config imports it).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

log = logging.getLogger("agent_harbor.agents")
REGISTRY_PATH = Path(__file__).with_name("agents.json")
# Telegram bot command names: 1-32 characters, lowercase letters, digits and underscores.
_COMMAND_RE = re.compile(r"[a-z0-9_]{1,32}")


@dataclass(frozen=True)
class AgentProfile:
    agent_id: str
    name: str
    emoji: str
    machine: str
    role: str
    default: bool
    aliases: tuple[str, ...]
    route_hints: tuple[re.Pattern, ...]
    command: str | None = None  # Telegram slash command ('/mini <message>'), from agents.json
    base_name: str = ""  # the agents.json name: stable identity words (engine caller), never renamed

    @property
    def display(self) -> str:
        """How the agent signs its chat replies: '🐢 Shelly'."""
        return f"{self.emoji} {self.name}"

    @property
    def self_label(self) -> str:
        """Descriptive label the worker passes to its Claude session ('You are the <label> in
        The owner's Agent Harbor'), so the session knows its own name without worker changes."""
        return f"{self.machine} agent {self.name}"

    @property
    def intro(self) -> str:
        return (
            f"You are {self.name} {self.emoji}, {self.role}, in Owner's Agent Harbor. "
            f"Your replies are shown in Telegram as '{self.display}: ...'; do not add your own name "
            "or emoji prefix."
        )


@dataclass(frozen=True)
class CoordinatorProfile:
    """The coordinator's own chat identity (agents.json "coordinator"). Not a worker: it has no
    token, no aliases and is never a routing target."""

    name: str
    emoji: str
    role: str

    @property
    def display(self) -> str:
        return f"{self.emoji} {self.name}"


def load_coordinator(path: Path | None = None) -> CoordinatorProfile:
    c = json.loads((path or REGISTRY_PATH).read_text(encoding="utf-8")).get("coordinator") or {}
    if not c.get("name") or not c.get("emoji"):  # fail closed: every system message needs a signer
        raise ValueError("agents.json needs a 'coordinator' entry with name and emoji")
    return CoordinatorProfile(name=c["name"], emoji=c["emoji"], role=c.get("role") or "the coordinator")


def load_registry(path: Path | None = None) -> dict[str, AgentProfile]:
    data = json.loads((path or REGISTRY_PATH).read_text(encoding="utf-8"))
    out: dict[str, AgentProfile] = {}
    for a in data["agents"]:
        out[a["agent_id"]] = AgentProfile(
            agent_id=a["agent_id"],
            name=a["name"],
            emoji=a["emoji"],
            machine=a["machine"],
            role=a.get("role") or a["machine"],
            default=bool(a.get("default")),
            aliases=tuple(s.lower() for s in a.get("aliases") or ()),
            route_hints=tuple(re.compile(h, re.IGNORECASE) for h in a.get("route_hints") or ()),
            command=_command(a),
            base_name=a["name"],
        )
    cmds = [p.command for p in out.values() if p.command]
    if len(cmds) != len(set(cmds)):  # fail closed: one command must reach exactly one agent
        raise ValueError(f"agents.json: duplicate agent command in {cmds}")
    defaults = [p for p in out.values() if p.default]
    if len(defaults) != 1:  # fail closed on a broken registry: routing needs exactly one default
        raise ValueError(f"agents.json needs exactly one default agent, found {len(defaults)}")
    return out


def _command(entry: dict) -> str | None:
    cmd = entry.get("command")
    if cmd is None:
        return None
    if not isinstance(cmd, str) or not _COMMAND_RE.fullmatch(cmd):
        raise ValueError(f"agents.json: bad command {cmd!r} for {entry.get('agent_id')}")
    return cmd


AGENTS: dict[str, AgentProfile] = load_registry()  # the agents.json defaults
COORDINATOR: CoordinatorProfile = load_coordinator()  # the agents.json default

# ---- effective identity (task 0081): settings first, agents.json as defaults ---------------------
#
# The source returns {"agents": {agent_id: {"name", "emoji", "role", "names": [every name it had]}},
# "coordinator": {"name", "emoji"}} with only the keys that are set. None installed: the defaults.
_override_source: Callable[[], dict] | None = None


def set_override_source(fn: Callable[[], dict] | None) -> None:
    global _override_source
    _override_source = fn


def _overrides() -> dict:
    if _override_source is None:
        return {}
    try:
        ov = _override_source()
    except Exception:  # noqa: BLE001 - a broken source must never break a reply: show the defaults
        log.exception("agent identity overrides unreadable; using agents.json")
        return {}
    return ov if isinstance(ov, dict) else {}


def _effective(base: AgentProfile, ov: dict | None) -> AgentProfile:
    if not ov:
        return base
    extra = [str(n).lower() for n in (ov.get("names") or ()) if n]
    if ov.get("name"):
        extra.append(str(ov["name"]).lower())
    aliases = base.aliases + tuple(dict.fromkeys(a for a in extra if a not in base.aliases))
    return replace(
        base,
        name=ov.get("name") or base.name,
        emoji=ov.get("emoji") or base.emoji,
        role=ov.get("role") or base.role,
        aliases=aliases,
    )


def coordinator() -> CoordinatorProfile:
    """The coordinator's effective chat identity (setting `coordinator.name|emoji`, else the file)."""
    ov = _overrides().get("coordinator") or {}
    if not ov:
        return COORDINATOR
    return replace(
        COORDINATOR, name=ov.get("name") or COORDINATOR.name, emoji=ov.get("emoji") or COORDINATOR.emoji
    )


def pilot_says(text: str, task_id: int | None = None) -> str:
    """Every message the coordinator itself sends (status, approvals, alerts, /projects, help,
    errors): '🐬 Pilot: text', or '🐬 Pilot (task 0007): text' when the task number is shown
    (same task-number rules as worker replies: see coordinator.service.shown_task)."""
    me = coordinator().display
    head = me if task_id is None else f"{me} (task {task_id:04d})"
    return f"{head}: {text}"


# 0143c: an execution lane is the same agent as its host (task 0130: `mini-chat` is Shelly's chat
# lane, sharing her sessions). Kept equal to lanes.LANE_HOSTS (checked by a test); copied here
# because this module imports nothing from the rest of agent_harbor.
LANE_HOSTS: dict[str, str] = {"mini-chat": "mini-worker"}


def profile(agent_id: str | None) -> AgentProfile | None:
    """The agent's EFFECTIVE profile (settings over agents.json). Identity fields (agent_id,
    machine, command, base_name, route hints) always come from the file. A lane id (`mini-chat`)
    resolves to its host's profile: its replies, cards and risky-action notices are Shelly's, never
    the coordinator's (0143c: they were all signed Pilot)."""
    key = agent_id or ""
    base = AGENTS.get(key) or AGENTS.get(LANE_HOSTS.get(key, ""))
    if base is None:
        return None
    return _effective(base, (_overrides().get("agents") or {}).get(base.agent_id))


def display(agent_id: str | None) -> str:
    """'🐢 Shelly' (or the renamed '🐢 Luna'): the effective name and emoji of an agent, or of the
    coordinator for an unknown / empty id."""
    p = profile(agent_id)
    return p.display if p is not None else coordinator().display


def display_name(agent_id: str | None, fallback: str | None = None) -> str:
    p = profile(agent_id)
    if p is not None:
        return p.display
    return fallback if fallback is not None else coordinator().display


def by_command(command: str) -> str | None:
    """The agent id whose 'command' is this ('mini' -> 'mini-worker'), or None. A rename never
    changes the command."""
    return next((p.agent_id for p in AGENTS.values() if p.command == command), None)


def commands() -> list[tuple[str, str]]:
    """(command, short description) per agent that has one, in registry order."""
    out = []
    for a in AGENTS:
        p = profile(a)
        if p.command:
            out.append((p.command, f"Ask {p.name} {p.emoji} ({p.machine}): /{p.command} <message>"))
    return out


def default_agent() -> str:
    return next(p.agent_id for p in AGENTS.values() if p.default)


def preference() -> tuple[str, ...]:
    """Order in which an untargeted request is offered to online workers: default (mini) first."""
    return tuple(sorted(AGENTS, key=lambda a: (not AGENTS[a].default, list(AGENTS).index(a))))


def taken_names(except_agent: str | None = None) -> set[str]:
    """Every word that already addresses someone (aliases, names, commands, the coordinator's
    name), lowercased, except those of `except_agent`: a new name must not take one of them."""
    out = {coordinator().name.lower(), COORDINATOR.name.lower()}
    for a in AGENTS:
        if a == except_agent:
            continue
        p = profile(a)
        out.update(p.aliases)
        out.update({p.name.lower(), p.base_name.lower()})
        if p.command:
            out.add(p.command)
    return out


def _aliases() -> dict[str, str]:
    """alias -> agent id. The file's aliases and names first (they always win a clash), then the
    effective names and every earlier name (design 7.3: 'shelly:' and 'luna:' both route)."""
    out: dict[str, str] = {}
    for p in AGENTS.values():
        for alias in (*p.aliases, p.name.lower()):
            out.setdefault(alias, p.agent_id)
    for a in AGENTS:
        p = profile(a)
        for alias in (*p.aliases, p.name.lower()):
            out.setdefault(alias, a)
    return out


def parse_explicit_target(text: str) -> tuple[str | None, str]:
    """'@inky do x', 'inky: do x', 'Inky, do x' -> ('macbook-worker', 'do x').

    A bare alias without '@' or a trailing ':'/',' is NOT a target ('mini is slow?' stays a
    normal message). An alias with nothing after it is not a target either."""
    word, _, rest = text.strip().partition(" ")
    w = word.lower()
    marked = w.startswith("@") or w.endswith(":") or w.endswith(",")
    key = w.lstrip("@").rstrip(":,")
    agent = _aliases().get(key)
    if agent is None or not marked or not rest.strip():
        return None, text
    return agent, rest.strip()


def hinted_agent(text: str) -> str | None:
    """A non-default agent whose route hints match the text (e.g. 'my MacBook', 'fine-tune a
    30b model'), or None (the default agent). Any hint of the default agent keeps it there."""
    default = profile(default_agent())
    if any(h.search(text) for h in default.route_hints):
        return None
    for p in AGENTS.values():
        if not p.default and any(h.search(text) for h in p.route_hints):
            return p.agent_id
    return None


def identity_payload(agent_id: str) -> dict | None:
    """Sent with every lease so the worker's Claude session knows who it is (effective name)."""
    p = profile(agent_id)
    if p is None:
        return None
    return {"agent_id": p.agent_id, "name": p.name, "emoji": p.emoji, "machine": p.machine, "intro": p.intro}
