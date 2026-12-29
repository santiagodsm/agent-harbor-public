"""The shared tools and skills catalog (the design notes).

Layout (one directory per entry, the directory name equals the manifest's `name`):

    tools/<name>/manifest.json     type "mcp" (an MCP server) or "cli" (a command-line tool)
    skills/<name>/manifest.json    type "skill", next to its SKILL.md (and any files it uses)

manifest.json:

    {"name": "harbor-hello", "description": "...", "version": "1.0.0", "type": "skill",
     "enabled": true,                       # global switch (false: nobody gets it)
     "agents": ["shelly", "inky", "family:*"],   # fnmatch patterns on agent names; [] = nobody
     "scopes": ["*"],                       # fnmatch patterns on the session scope (default *)
     "machines": ["mini"],                  # optional (task 0107): machines it loads on; absent = all
     "secrets": [{"env": "FOO_API_KEY", "keychain": "agent-harbor-foo"}],
     "mcp": {"command": "...", "args": [...], "env": {...}}     # type mcp (stdio), or
     "mcp": {"type": "http", "url": "...", "headers": {...}}    # type mcp (http/sse)
     "cli": {"path": "bin"}}                # type cli: directory (relative to the entry) put on PATH

Agent and scope names are data: a future family agent ("family:andy") gets a tool by adding a
pattern to its manifest, never by changing worker code. Secrets are Keychain service names; their
values are read at launch (worker/session.py), go only into the Claude process environment, and
are referenced from the generated MCP config as ${ENV_NAME} (expanded by Claude Code), so no
secret is ever written to disk or put on a command line.

An invalid manifest is skipped with a warning; it never breaks a session.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
import shutil
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("agent_harbor.worker.catalog")

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ENV_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,99}")
KEYCHAIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
TYPES = ("mcp", "cli", "skill")
MANIFEST = "manifest.json"
PYTHON_VAR = "${HARBOR_PYTHON}"  # replaced by the worker's own Python (its venv) in mcp/cli fields
ENTRY_DIR_VAR = "${HARBOR_ENTRY_DIR}"  # replaced by the entry's absolute directory in mcp/cli fields
# Names that must never be set from a manifest (they would change how Claude or the hook runs).
_RESERVED_ENV = {"PATH", "HOME", "DISABLE_AUTOUPDATER", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class Secret:
    env: str
    keychain: str


@dataclass(frozen=True)
class Entry:
    name: str
    description: str
    version: str
    type: str
    path: Path  # the entry's directory
    enabled: bool = False
    agents: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ("*",)
    machines: tuple[str, ...] = ()  # task 0107 (browser design 3): () = every machine
    secrets: tuple[Secret, ...] = ()
    mcp: dict = field(default_factory=dict)
    cli: dict = field(default_factory=dict)

    def allowed(self, names: Iterable[str], scope: str, machine: str | None = None) -> bool:
        """Enabled for this session: globally on, one of the agent's names matches `agents`, and
        the scope matches `scopes`. Matching is fnmatch, case-sensitive. An entry with `machines`
        (task 0107) loads only when the session's machine is one of them; an unknown machine
        (None or "") never matches such an entry (fail closed)."""
        if not self.enabled:
            return False
        if self.machines and (not machine or machine not in self.machines):
            return False
        names = [n for n in names if n]
        agent_ok = any(fnmatch.fnmatchcase(n, pat) for n in names for pat in self.agents)
        scope_ok = any(fnmatch.fnmatchcase(scope or "", pat) for pat in self.scopes)
        return agent_ok and scope_ok


def _str_list(m: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    v = m.get(key, list(default))
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise ManifestError(f"{key} must be a list of non-empty strings")
    return tuple(v)


def parse_manifest(path: Path, expected_types: tuple[str, ...] = TYPES) -> Entry:
    try:
        m = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ManifestError(f"unreadable manifest: {e}") from e
    return parse_manifest_data(m, path, expected_types)


def parse_manifest_data(m, path: Path, expected_types: tuple[str, ...] = TYPES) -> Entry:
    """Validate an already-read manifest (task 0074: personal tools adjust it before checking).
    `path` is where the manifest lives; its directory is the entry."""
    if not isinstance(m, dict):
        raise ManifestError("manifest is not a JSON object")
    name = m.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ManifestError(f"invalid name {name!r} (lowercase letters, digits, '-')")
    if name != path.parent.name:
        raise ManifestError(f"name {name!r} differs from its directory {path.parent.name!r}")
    typ = m.get("type")
    if typ not in expected_types:
        raise ManifestError(f"type {typ!r} not one of {', '.join(expected_types)}")
    for key in ("description", "version"):
        if not isinstance(m.get(key), str) or not m[key].strip():
            raise ManifestError(f"{key} is required")
    if not isinstance(m.get("enabled", False), bool):
        raise ManifestError("enabled must be true or false")
    secrets = []
    for s in m.get("secrets", []) or []:
        if not isinstance(s, dict):
            raise ManifestError("each secret is an object {env, keychain}")
        env, kc = s.get("env"), s.get("keychain")
        if not isinstance(env, str) or not ENV_RE.fullmatch(env) or env in _RESERVED_ENV:
            raise ManifestError(f"invalid secret env name {env!r}")
        if not isinstance(kc, str) or not KEYCHAIN_RE.fullmatch(kc):
            raise ManifestError(f"invalid keychain service name {kc!r}")
        secrets.append(Secret(env, kc))
    mcp: dict = {}
    cli: dict = {}
    if typ == "mcp":
        mcp = m.get("mcp")
        if not isinstance(mcp, dict):
            raise ManifestError("type mcp needs an 'mcp' object")
        kind = mcp.get("type", "stdio")
        if kind == "stdio":
            if not isinstance(mcp.get("command"), str) or not mcp["command"]:
                raise ManifestError("mcp.command is required for a stdio server")
            args = mcp.get("args", [])
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ManifestError("mcp.args must be a list of strings")
        elif kind in ("http", "sse"):
            if not isinstance(mcp.get("url"), str) or not mcp["url"].startswith(("https://", "http://")):
                raise ManifestError("mcp.url is required for an http/sse server")
        else:
            raise ManifestError(f"mcp.type {kind!r} not one of stdio, http, sse")
        for key in ("env", "headers"):
            v = mcp.get(key, {})
            if not isinstance(v, dict) or not all(isinstance(x, str) for x in v.values()):
                raise ManifestError(f"mcp.{key} must map strings to strings")
            if key == "env" and any(k in _RESERVED_ENV or not ENV_RE.fullmatch(k) for k in v):
                raise ManifestError("mcp.env has an invalid or reserved name")
    elif typ == "cli":
        cli = m.get("cli") or {}
        if not isinstance(cli, dict) or not isinstance(cli.get("path", "bin"), str):
            raise ManifestError("cli.path must be a directory relative to the entry")
        rel = cli.get("path", "bin")
        if rel.startswith("/") or ".." in Path(rel).parts:
            raise ManifestError("cli.path must stay inside the entry directory")
    elif not (path.parent / "SKILL.md").is_file():
        raise ManifestError("a skill needs SKILL.md next to its manifest")
    return Entry(
        name=name,
        description=m["description"].strip(),
        version=m["version"].strip(),
        type=typ,
        path=path.parent.resolve(),
        enabled=bool(m.get("enabled", False)),
        agents=_str_list(m, "agents", ()),
        scopes=_str_list(m, "scopes", ("*",)),
        machines=_str_list(m, "machines", ()),
        secrets=tuple(secrets),
        mcp=dict(mcp),
        cli=dict(cli),
    )


def default_root() -> Path | None:
    """The catalog shipped with the code (agent_harbor/tool_paths.catalog_root, one definition)."""
    from agent_harbor import tool_paths

    return tool_paths.catalog_root()


def load(root: Path | None) -> tuple[list[Entry], list[str]]:
    """Every valid entry under root/tools and root/skills, plus warnings for the invalid ones."""
    entries: list[Entry] = []
    warnings: list[str] = []
    if root is None:
        return entries, ["no tools/skills catalog found"]
    seen: set[str] = set()
    for sub, types in (("tools", ("mcp", "cli")), ("skills", ("skill",))):
        base = root / sub
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir() or d.name.startswith((".", "_")) or d.is_symlink():
                continue
            mf = d / MANIFEST
            if not mf.is_file():
                warnings.append(f"{sub}/{d.name}: no {MANIFEST}")
                continue
            try:
                e = parse_manifest(mf, types)
            except ManifestError as err:
                warnings.append(f"{sub}/{d.name}: {err}")
                continue
            if e.name in seen:
                warnings.append(f"{sub}/{d.name}: duplicate name, skipped")
                continue
            seen.add(e.name)
            entries.append(e)
    return entries, warnings


def enabled_for(
    entries: Iterable[Entry], names: Iterable[str], scope: str, machine: str | None = None
) -> list[Entry]:
    names = list(names)
    return [e for e in entries if e.allowed(names, scope, machine)]


SecretReader = Callable[[str], str]


def resolve_secrets(
    entries: Iterable[Entry], reader: SecretReader
) -> tuple[list[Entry], dict[str, str], list[str]]:
    """Read every required secret from the Keychain. An entry whose secret is missing is dropped
    (it would only fail at run time); the warning names the entry and the Keychain service, never
    a value. Returns (usable entries, env with the secret values, warnings)."""
    usable: list[Entry] = []
    env: dict[str, str] = {}
    warnings: list[str] = []
    for e in entries:
        values: dict[str, str] = {}
        missing = None
        for s in e.secrets:
            try:
                v = reader(s.keychain)
            except Exception:  # noqa: BLE001 - any failure means "not available"
                v = ""
            if not v:
                missing = s.keychain
                break
            values[s.env] = v
        if missing is not None:
            warnings.append(f"{e.name}: Keychain item '{missing}' not available; {e.type} not loaded")
            continue
        usable.append(e)
        env.update(values)
    return usable, env, warnings


def _subst(value: str, entry: Entry) -> str:
    # ${HARBOR_PYTHON}: the worker venv's interpreter (task 0033: the ask MCP server runs on it)
    return value.replace(ENTRY_DIR_VAR, str(entry.path)).replace(PYTHON_VAR, sys.executable)


def mcp_config(entries: Iterable[Entry]) -> dict:
    """The `--mcp-config` JSON for the enabled MCP entries. Secret values never appear here: each
    secret's env var is passed through as "${NAME}", which Claude Code expands from its own
    environment (verified on 2.1.311)."""
    servers: dict[str, dict] = {}
    for e in entries:
        if e.type != "mcp":
            continue
        m = e.mcp
        kind = m.get("type", "stdio")
        if kind == "stdio":
            srv: dict = {
                "type": "stdio",
                "command": _subst(m["command"], e),
                "args": [_subst(a, e) for a in m.get("args", [])],
            }
            env = {k: _subst(v, e) for k, v in (m.get("env") or {}).items()}
            for s in e.secrets:
                env[s.env] = "${%s}" % s.env
            if env:
                srv["env"] = env
        else:
            srv = {"type": kind, "url": m["url"]}
            if m.get("headers"):
                srv["headers"] = dict(m["headers"])
        servers[e.name] = srv
    return {"mcpServers": servers}


def cli_paths(entries: Iterable[Entry]) -> list[str]:
    out = []
    for e in entries:
        if e.type == "cli":
            p = (e.path / _subst(e.cli.get("path", "bin"), e)).resolve()
            if p.is_dir() and p.is_relative_to(e.path):
                out.append(str(p))
    return out


def stage_skills(entries: Iterable[Entry], dest: Path) -> list[str]:
    """Copy the enabled skills into dest/.claude/skills/<name>/ (dest is passed to Claude Code with
    --add-dir; Claude Code 2.1.311 loads .claude/skills from --add-dir directories). The manifest
    is not copied; symlinks inside a skill are not followed. Returns the staged names."""
    skills_dir = dest / ".claude" / "skills"
    if skills_dir.exists():
        shutil.rmtree(skills_dir)
    staged = []
    for e in entries:
        if e.type != "skill":
            continue
        skills_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copytree(
            e.path,
            skills_dir / e.name,
            symlinks=True,
            ignore=shutil.ignore_patterns(MANIFEST, ".*"),
        )
        staged.append(e.name)
    return staged
