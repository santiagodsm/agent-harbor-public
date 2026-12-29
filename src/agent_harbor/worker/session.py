"""What every Claude Code process the worker starts gets, whatever the task kind
(the design notes). Called from runner_claude._invoke, the single launch path.

argv added to the runner's command:
    --dangerously-skip-permissions          full access as the worker's unix user (no sandbox,
                                             no permission prompts; NO sudo is configured)
    --settings <json>                        the audit hook (PreToolUse, every tool) and
                                             disableAllHooks=false so no other settings file
                                             can switch it off
    --strict-mcp-config --mcp-config <json>  only the catalog's MCP servers enabled for this
                                             agent + scope (inline JSON, secrets as ${NAME})
    --add-dir <session dir>                  only when skills are enabled: the per-session
                                             directory with .claude/skills/<name>/ copies

env added: DISABLE_AUTOUPDATER=1 (always), the enabled entries' secrets (read from the Keychain
now, never written anywhere), and the enabled CLI tools' directories in front of PATH.

Task 0085 (A4b, design 7.4): the lease's settings snapshot (awareness/access.py) is verified here.
Tools he turned off are not loaded at all (`tools.<name>.enabled` false, Drive with both accounts
`off`, contacts-write with contact edits off); a `read` level sets HARBOR_ACCESS_* env flags that
the wrappers honour (write subcommands refuse, exit 4). This does not depend on the risky-actions
hook (log-only). A snapshot whose hash does not match runs restricted (read only). No snapshot or
no rows: argv and env exactly as before.

Verified on Claude Code 2.1.311 (MacBook, 2026-10-26): skills in <dir>/.claude/skills under
--add-dir appear in the session's skill list; --mcp-config accepts inline JSON and expands
${VAR} from the process environment; --settings hooks run under bypassPermissions and receive
session_id, cwd, tool_name, tool_input on stdin.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.awareness import access
from agent_harbor.worker import (
    ask_park,
    audit_hook,
    catalog,
    engine_session,
    handoff,
    keychain,
    personal_tools,
)
from agent_harbor.worker.settings import WorkerConfig

log = logging.getLogger("agent_harbor.worker.session")

SKIP_PERMISSIONS = "--dangerously-skip-permissions"


@dataclass
class Session:
    argv: list[str]
    env: dict[str, str]  # values may be secrets: never log this
    session_dir: Path | None = None
    skills: list[str] = field(default_factory=list)
    mcp_servers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # task 0065: the enabled CLI tools (name, description). A CLI tool is only a directory on PATH,
    # so without this the model never learns it exists or how to use it (runner_claude adds it to
    # the chat brief).
    cli_tools: list[tuple[str, str]] = field(default_factory=list)
    # task 0074: the agent's own tools (name, kind, description) loaded this session, the ones that
    # did not load (one line each, shown to the agent so it can fix them), its tools directory
    # ("" = no personal tools for this session), and the personal CLI directories, which go at the
    # END of PATH (they can never hide a system or catalog command).
    personal_tools: list[tuple[str, str, str]] = field(default_factory=list)
    personal_problems: list[str] = field(default_factory=list)
    personal_dir: str = ""
    path_append: list[str] = field(default_factory=list)

    def cleanup(self) -> None:
        if self.session_dir is not None:
            shutil.rmtree(self.session_dir, ignore_errors=True)


def agent_names(cfg: WorkerConfig, task: dict) -> list[str]:
    """The names catalog patterns are matched against: the configured agent name (shelly, inky,
    family:andy) and the coordinator's agent id (mini-worker, macbook-worker)."""
    from agent_harbor.lanes import host_of

    aid = task.get("agent_id")
    out = []
    # task 0130: the chat lane (mini-chat) matches as its host too (mini-worker), first
    for n in (cfg.agent_name, task.get("agent_name"), host_of(aid) if isinstance(aid, str) else aid, aid):
        if isinstance(n, str) and n.strip() and n.strip() not in out:
            out.append(n.strip())
    return out


def machine_of(task: dict, env=None) -> str:
    """Task 0107: the machine this worker runs on, for catalog entries with `machines` ("mini",
    "macbook"): HARBOR_MACHINE, else the coordinator's agent id ("mini-worker" -> "mini"). Unknown
    = "" (an entry limited to some machines then does not load)."""
    env = os.environ if env is None else env
    m = str(env.get("HARBOR_MACHINE") or "").strip()
    if m:
        return m
    from agent_harbor.lanes import host_of

    aid = task.get("agent_id")
    aid = host_of(aid) if isinstance(aid, str) else aid  # task 0130: mini-chat runs on the mini
    if isinstance(aid, str) and aid.endswith("-worker"):
        return aid.removesuffix("-worker")
    return ""


BROWSER_ENTRY = "browser"


def browser_env(task: dict, view, names: list[str], scope: str) -> dict[str, str]:
    """Task 0107 (browser design 3): who the browser tool acts for, from the verified lease (the
    settings snapshot's person), never from the model. {} = the tool is not loaded."""
    tid = task.get("task_id")
    if not getattr(view, "present", False) or not getattr(view, "ok", False) or not view.person:
        return {}
    if not isinstance(tid, int) or isinstance(tid, bool):
        return {}
    return {
        "HARBOR_BROWSER_PERSON": view.person,
        "HARBOR_BROWSER_SCOPE": scope,
        "HARBOR_BROWSER_TASK": str(tid),
        "HARBOR_BROWSER_CALLER": names[0] if names else "",
    }


def scope_of(task: dict) -> str:
    """The session scope: what the coordinator says (task["scope"], e.g. "family:household"),
    else "project:<name>" for project work, else "personal"."""
    s = task.get("scope")
    if isinstance(s, str) and s.strip():
        return s.strip()
    p = task.get("project")
    if isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"]:
        return f"project:{p['name']}"
    return "personal"


def hook_settings(cfg: WorkerConfig, agent: str, scope: str, task_id, kind: str) -> dict:
    cmd = [
        sys.executable,
        "-I",
        str(Path(audit_hook.__file__).resolve()),
        "--log",
        str(cfg.audit_log_path),
        "--agent",
        agent or "?",
        "--scope",
        scope,
        "--task",
        str(task_id if task_id is not None else ""),
        "--kind",
        kind or "",
        "--max-bytes",
        str(int(cfg.audit_max_bytes)),
        "--keep",
        str(int(cfg.audit_keep)),
    ]
    return {
        "disableAllHooks": False,
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": shlex.join(cmd), "timeout": 10}],
                }
            ]
        },
    }


def prepare(cfg: WorkerConfig, task: dict | None, reader: catalog.SecretReader | None = None) -> Session:
    """Build the session's argv and env. Never raises for catalog problems (they become warnings
    and the affected entries are simply not loaded)."""
    task = task or {}
    # review fix wave B (8): Keychain first, secrets.env fallback for the harbor-files agents token
    reader = reader or keychain.read_token_with_fallback(cfg.secrets_env_path)
    names = agent_names(cfg, task)
    scope = scope_of(task)
    kind = str(task.get("kind") or "chat")
    task_id = task.get("task_id")
    warnings: list[str] = []

    try:
        cfg.audit_log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as e:  # the hook fails open too; say so in the worker log
        warnings.append(f"audit log dir not creatable: {e}")

    root = cfg.catalog_dir if cfg.catalog_dir is not None else catalog.default_root()
    entries, w = catalog.load(root)
    warnings += w
    machine = machine_of(task)
    enabled = catalog.enabled_for(entries, names, scope, machine)
    personal, problems, pdir = _personal(cfg, task, entries, kind)
    enabled += catalog.enabled_for(personal, names, scope, machine)
    enabled = engine_session.filter_entries(enabled, cfg, task)  # task 0048: engine tool / act tasks
    view = access.verify(task)  # task 0085 (A4b): his access settings from the lease
    if view.problem:
        warnings.append(f"{view.problem}: running read only")
    drop = access.dropped_tools(view, [e.name for e in enabled])
    enabled = [e for e in enabled if e.name not in drop]
    benv = browser_env(task, view, names, scope)  # task 0107: identity for the browser tool
    if any(e.name == BROWSER_ENTRY for e in enabled) and not benv:
        warnings.append("browser: no verified person or task for this session; tool not loaded")
        enabled = [e for e in enabled if e.name != BROWSER_ENTRY]
    usable, secret_env, w = catalog.resolve_secrets(enabled, reader)
    warnings += w

    settings = hook_settings(cfg, names[0] if names else "", scope, task_id, kind)
    # task 0033 (W1): the risky-actions hook (runs even under bypassPermissions) + Ask run files
    risky_group, ask_env, w = ask_park.prepare(cfg, task, names, scope, kind)
    warnings += w
    settings["hooks"]["PreToolUse"].append(risky_group)
    argv = [SKIP_PERMISSIONS, "--settings", json.dumps(settings, separators=(",", ":"))]
    argv += engine_session.extra_argv(task)  # task 0048: act tasks lose the built-in tools
    mcp = catalog.mcp_config(usable)
    argv += ["--strict-mcp-config"]
    if mcp["mcpServers"]:
        argv += ["--mcp-config", json.dumps(mcp, separators=(",", ":"))]

    session_dir = None
    skills: list[str] = []
    if any(e.type == "skill" for e in usable):
        label = f"task-{int(task_id)}" if isinstance(task_id, int) else "adhoc"
        session_dir = cfg.session_root / f"{label}-{os.getpid()}"
        try:
            shutil.rmtree(session_dir, ignore_errors=True)
            session_dir.mkdir(parents=True, mode=0o700)
            skills = catalog.stage_skills(usable, session_dir)
            argv += ["--add-dir", str(session_dir)]
        except OSError as e:
            warnings.append(f"skills not staged: {e}")
            shutil.rmtree(session_dir, ignore_errors=True)
            session_dir, skills = None, []

    env = {"DISABLE_AUTOUPDATER": "1", **secret_env, **ask_env, **engine_session.env(cfg, task)}
    env.update(access.session_env(view))  # task 0085: read-only flags for the wrappers
    if any(e.name == handoff.CATALOG_ENTRY for e in usable):
        env.update(handoff.session_env(cfg, task))  # task 0142: harbor-handoff to the other agent
    if any(e.name == BROWSER_ENTRY for e in usable):
        env.update(benv)
    own = {e.name for e in personal}
    paths = catalog.cli_paths([e for e in usable if e.name not in own])
    if paths:
        env["PATH"] = os.pathsep.join(paths)  # prepended by the caller (see apply_env)
    if pdir:  # task 0074: what harbor-tools needs (tools/harbor-tools/bin/harbor-tools)
        env["HARBOR_AGENT_TOOLS_DIR"] = pdir
        env["HARBOR_TOOLS_AGENT"] = cfg.agent_name
        env["HARBOR_TOOLS_PYTHON"] = sys.executable
        if cfg.catalog_dir is not None:
            env["HARBOR_CATALOG_DIR"] = str(cfg.catalog_dir)

    for msg in warnings:
        log.warning("claude session (task %s): %s", task_id, msg)
    return Session(
        argv=argv,
        env=env,
        session_dir=session_dir,
        skills=skills,
        mcp_servers=sorted(mcp["mcpServers"]),
        warnings=warnings,
        cli_tools=[
            (e.name, e.description + access.tool_note(view, e.name))
            for e in usable
            if e.type == "cli" and e.name not in own
        ],
        personal_tools=[(e.name, e.type, e.description) for e in usable if e.name in own],
        personal_problems=problems,
        personal_dir=pdir,
        path_append=catalog.cli_paths([e for e in usable if e.name in own]),
    )


def _personal(cfg: WorkerConfig, task: dict, catalog_entries, kind: str):
    """Task 0074: the agent's own enabled, valid tools and skills, plus one line per entry that did
    not load. Reviews never get them (a review checks exactly the assigned commit). Never raises."""
    if kind == "review" or not personal_tools.AGENT_RE.fullmatch(cfg.agent_name or ""):
        return [], [], ""
    base = personal_tools.agent_dir(cfg.personal_tools_root, cfg.agent_name)
    try:
        entries, statuses = personal_tools.scan_dir(
            base, cfg.agent_name, catalog_entries, ask_park.rules_path()
        )
    except Exception as e:  # noqa: BLE001 - a broken personal area must never break the session
        log.warning("personal tools of %s not loaded: %s", cfg.agent_name, e)
        return [], [f"(all) not loaded: {e}"[:300]], str(base)
    problems = [f"{s.name}: {s.problem}"[:300] for s in statuses if s.enabled and s.problem]
    for p in problems:
        log.warning("personal tool of %s skipped: %s", cfg.agent_name, p)
    return entries, problems, str(base)


BUILD_TOOLS_BRIEF = (
    "You can and should build the tools you need. When a job needs a script, command-line tool, MCP "
    "server or skill you do not have (for example an HTML email builder), build it yourself right away "
    "with harbor-tools: `harbor-tools new <name> --kind cli|mcp|skill`, edit the files, test it by "
    "running it, then `harbor-tools show <name>` to check it loads. It is in your next sessions with no "
    "review and no install; in this session run it by its path. Never answer that you cannot build "
    "tools and never ask permission to build one: build it, test it, and tell Owner in one line "
    "what you built and why. " + personal_tools.LIMIT_NOTE + " A tool may call harbor-mail send or "
    "harbor-contacts-edit, which still need his approval, and the risky-actions checks apply to "
    "everything you run. If a personal tool is not enough and Agent Harbor's own code must change, "
    "never edit the installed app: start the reviewed change yourself with the engine tool dev_request "
    "(or hand the request to Shelly with harbor-handoff when you do not have the engine tool), tell "
    "Owner in one line what you started, and finish his request when it lands. Never ask him to "
    "type /dev, never send him to another chat."
)


def tools_brief(session: Session) -> str:
    """The part of a chat brief that lists the enabled command-line tools and how to use them, the
    agent's own tools (task 0074) and the standing instruction to build what it needs."""
    lines = []
    if session.cli_tools:
        lines.append(
            "Your command-line tools (run them with Bash; JSON out). Use them; do not claim you lack them:"
        )
        for name, desc in session.cli_tools:
            lines.append(f"- {name}: {desc}")
    if session.personal_tools:
        lines.append(f"Tools and skills you built yourself (in {session.personal_dir}):")
        for name, kind, desc in session.personal_tools:
            lines.append(f"- {name} ({kind}): {desc}")
    if session.personal_problems:
        lines.append("Your own tools that did NOT load this session (fix them, check: harbor-tools show):")
        lines.extend(f"- {p}" for p in session.personal_problems)
    if session.personal_dir:
        lines.append(BUILD_TOOLS_BRIEF)
    return "\n".join(lines)


def apply_env(base: dict[str, str], session: Session) -> dict[str, str]:
    env = dict(base)
    for k, v in session.env.items():
        if k == "PATH":
            env["PATH"] = v + (os.pathsep + base["PATH"] if base.get("PATH") else "")
        else:
            env[k] = v
    if session.path_append:  # task 0074: personal CLI tools after everything else
        env["PATH"] = os.pathsep.join([p for p in [env.get("PATH", "")] if p] + session.path_append)
    env["DISABLE_AUTOUPDATER"] = "1"
    return env
