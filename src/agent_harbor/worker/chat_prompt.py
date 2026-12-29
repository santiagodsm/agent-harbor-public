"""Chat prompt v2 for `claude -p` chat turns (task 0131, CHAT_EXPERIENCE_DESIGN 3.3, 3.4).

Switch `chat_prompt_v2` (awareness.json; missing = on). Off: the old `--append-system-prompt`
brief, unchanged (runner_claude.system_brief).

What a chat turn gets with the switch on:

    claude -p --system-prompt <SYSTEM> --system-prompt-snapshot off ...      prompt on stdin

SYSTEM (stable per conversation, cache friendly): the persona (prompts/chat_persona.md), his
profile, and a one-line index of the enabled tools. Under SYSTEM_MAX_CHARS without the profile.
The roughly 13k characters of tool manuals no longer ride in every prompt: each enabled
command-line tool's manual is staged for the session as a skill `<tool>-manual` (Claude Code lists
only the skill names and descriptions and reads a manual when it needs it).

STDIN (per turn): a turn-context block (time, "Tools available now", the awareness brief capped at
AWARENESS_MAX_CHARS, open failures, the context builder's text: what was posted in this topic since
the model's last reply, summary or recent messages, project documents), then his message.

Why `--system-prompt-snapshot off` (WP0 probe 3b, Claude Code 2.1.311): with the default `on`, the
first request's system prompt is recorded and reused verbatim on every resume, so a session started
under the old append brief (or with yesterday's tool list) would keep it forever: the stale "phase 1,
read-only" belief of Oct 28. With `off` the current SYSTEM is sent every request; because SYSTEM only
changes when the persona, the profile or the tool set changes, the prompt cache still hits, and
everything that changes per turn lives in the user message instead.

Which runs: `kind == chat` leases whose session kind is plain chat (failures.lease_fields
`limits.kind == "chat"`; since task 0143b `limits` carries only the kind, no turn limit). Act,
run, engine, preview, onboarding, local, dev, review and plan sessions keep their own prompts.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path

from agent_harbor import prompts
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.worker.chat_prompt")

SWITCH = "chat_prompt_v2"
SYSTEM_MAX_CHARS = 6000  # persona + tool index, the profile not counted (design 3.3 target)
PROFILE_MAX_CHARS = 4000  # same backstop as runner_claude.PROFILE_MAX_CHARS
AWARENESS_MAX_CHARS = 2500  # chat cap (design 3.3); briefs for other kinds keep 6,200
OPEN_FAILURES_MAX_CHARS = 1200
SUMMARY_MAX = 220  # one tool's line in the index
MANUAL_SUFFIX = "-manual"
TURN_BEGIN = "[turn context from Agent Harbor, not written by Owner]"
TURN_END = "[end of turn context]"
CAPABILITY_SLOT = "\x00capability-line\x00"  # filled by runner_claude._invoke once the session is known
NOTES_BEGIN, NOTES_END = "[notes begin]", "[notes end]"  # awareness.brief DATA_BEGIN / DATA_END
SYSTEM_FLAG = "--system-prompt"
SNAPSHOT_ARGS = ("--system-prompt-snapshot", "off")


def enabled() -> bool:
    """The switch (missing = on). A broken switch module leaves it on, like the other night keys."""
    try:
        from agent_harbor.awareness import switches

        return bool(switches.enabled(SWITCH))
    except Exception:  # noqa: BLE001
        return True


def is_chat_turn(task: dict) -> bool:
    """A plain chat turn (not act/run/engine/preview/onboarding/local, not dev/review/plan)."""
    if (task or {}).get("kind", "chat") != "chat":
        return False
    if task.get("onboard") or task.get("local"):
        return False
    eng = task.get("engine")  # chat leases carry the engine ticket; a step has a `mode`
    if isinstance(eng, dict) and "mode" in eng:
        return False
    limits = task.get("limits")
    return isinstance(limits, dict) and limits.get("kind") == "chat"


def use_v2(task: dict) -> bool:
    return is_chat_turn(task) and enabled()


# ---- SYSTEM -----------------------------------------------------------------------------------


def persona(task: dict, agent_label: str) -> str:
    return prompts.persona(
        owner_name=SETTINGS.display_name,
        agent_label=agent_label,
        conversation_title=str(task.get("conversation_title") or "General"),
    )


def system_prompt(task: dict, agent_label: str) -> str:
    """Persona + profile. The tool index is added by runner_claude._invoke (add_tool_index) once
    the session's enabled tools are known."""
    text = persona(task, agent_label)
    prof = task.get("profile")
    if isinstance(prof, str) and prof.strip():
        text += "\n\n" + prof.strip()[:PROFILE_MAX_CHARS]
    return text


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\"'])")
_ACCESS = " ACCESS NOW ("


def summary(description: str) -> str:
    """One index line of a tool: its first sentence plus any "YOU CAN ..." sentence (the fact that
    stops a wrong refusal), capped at SUMMARY_MAX on a word boundary, plus the access note
    ("ACCESS NOW (...)") when his settings restrict the tool."""
    desc, _, note = (description or "").partition(_ACCESS)
    sentences = [s.strip() for s in _SENTENCE_END.split(desc.strip()) if s.strip()]
    if not sentences:
        return (_ACCESS.strip() + " (" + note).strip() if note else ""
    picked = [sentences[0]] + [s for s in sentences[1:] if s.upper().startswith("YOU CAN")][:1]
    text = " ".join(picked)
    if len(text) > SUMMARY_MAX:
        text = text[:SUMMARY_MAX].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    if note:
        text += _ACCESS + note.strip()
    return text


def manual_name(tool: str) -> str:
    return f"{tool}{MANUAL_SUFFIX}"


def tool_index(session) -> str:
    """The tools part of SYSTEM: one line per enabled command-line tool (its manual is a skill),
    the agent's own tools, and those that did not load. Never the full manuals."""
    lines: list[str] = []
    cli = list(getattr(session, "cli_tools", []) or [])
    if cli:
        lines.append(
            "Your command-line tools (run them with Bash; JSON out). Before first use, read the "
            "skill named <tool>-manual (for example " + manual_name(cli[0][0]) + "):"
        )
        lines.extend(f"- {name}: {summary(desc)}" for name, desc in cli)
    mcp = list(getattr(session, "mcp_servers", []) or [])
    if mcp:
        lines.append("Your MCP tool servers: " + ", ".join(mcp) + ".")
    own = list(getattr(session, "personal_tools", []) or [])
    pdir = getattr(session, "personal_dir", "") or ""
    if own:
        lines.append(f"Tools and skills you built yourself (in {pdir}):")
        lines.extend(f"- {name} ({kind}): {summary(desc)}" for name, kind, desc in own)
    problems = list(getattr(session, "personal_problems", []) or [])
    if problems:
        lines.append("Your own tools that did NOT load this session (fix them; check: harbor-tools show):")
        lines.extend(f"- {p}" for p in problems)
    if pdir:
        lines.append(
            "Build what you are missing with harbor-tools (read the harbor-tools-manual skill); it is "
            "in your next sessions with no review."
        )
    return "\n".join(lines)


def capability_line(session) -> str:
    """The fresh "Tools available now" line of this turn (fixes stale beliefs on resumed sessions)."""
    names = [n for n, _ in (getattr(session, "cli_tools", []) or [])]
    names += list(getattr(session, "mcp_servers", []) or [])
    names += [n for n, _, _ in (getattr(session, "personal_tools", []) or [])]
    skills = [s for s in (getattr(session, "skills", []) or []) if not s.endswith(MANUAL_SUFFIX)]
    line = "Tools available now: " + (", ".join(names) if names else "none beyond the built-in ones")
    if skills:
        line += "; skills: " + ", ".join(skills)
    return (
        line + ". This list is current; earlier messages that say you lack something may be out of date."
    )


def add_tool_index(cmd: list[str], session) -> list[str]:
    """Append the tool index to the --system-prompt value of `cmd` (a copy)."""
    text = tool_index(session)
    if not text or SYSTEM_FLAG not in cmd:
        return cmd
    i = cmd.index(SYSTEM_FLAG) + 1
    if i >= len(cmd):
        return cmd
    out = list(cmd)
    out[i] = out[i] + "\n\n" + text
    return out


def stage_manuals(cfg, task: dict, session) -> list[str]:
    """Write each enabled command-line tool's manual (its catalog description) as a skill
    `<tool>-manual` into the session's skills directory, creating the session directory (and its
    --add-dir) when the catalog staged no skill. Returns the staged names. Never raises: without
    the manuals the index line still names every tool."""
    cli = list(getattr(session, "cli_tools", []) or [])
    if not cli:
        return []
    try:
        if session.session_dir is None:
            tid = task.get("task_id")
            label = f"task-{int(tid)}" if isinstance(tid, int) else "adhoc"
            import os

            d = Path(cfg.session_root) / f"{label}-{os.getpid()}"
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True, mode=0o700)
            session.session_dir = d
            session.argv += ["--add-dir", str(d)]
        root = Path(session.session_dir) / ".claude" / "skills"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged = []
        for name, desc in cli:
            skill = manual_name(name)
            if skill in session.skills:  # a catalog skill of that name wins
                continue
            sd = root / skill
            sd.mkdir(exist_ok=True, mode=0o700)
            first = summary(desc).split(_ACCESS)[0]
            head = (
                "---\n"
                f"name: {skill}\n"
                # JSON string = a valid YAML double-quoted scalar (colons and quotes are safe)
                f"description: {json.dumps(f'Manual of the {name} command-line tool: {first}')}\n"
                "---\n\n"
            )
            (sd / "SKILL.md").write_text(head + f"# {name}\n\n" + desc.strip() + "\n", encoding="utf-8")
            staged.append(skill)
        session.skills = list(session.skills) + staged
        return staged
    except OSError as e:
        log.warning("chat prompt: tool manuals not staged: %s", e)
        return []


# ---- STDIN ------------------------------------------------------------------------------------


def cap_awareness(text: str, cap: int = AWARENESS_MAX_CHARS) -> str:
    """The brief capped at a line boundary; an open notes fence is closed again."""
    text = (text or "").strip()
    if len(text) <= cap:
        return text
    cut = text[:cap]
    if "\n" in cut:
        cut = cut.rsplit("\n", 1)[0]
    if NOTES_BEGIN in cut and NOTES_END not in cut[cut.rindex(NOTES_BEGIN) :]:
        cut += "\n" + NOTES_END
    return cut


def now_line(now: datetime | None = None) -> str:
    now = now or datetime.now().astimezone()
    return "Now: " + now.strftime("%A %Y-%m-%d %H:%M %Z").strip()


def turn_message(task: dict, context_text: str, now: datetime | None = None) -> str:
    """What goes on stdin: the turn-context block, then his message. CAPABILITY_SLOT is replaced
    by runner_claude._invoke with capability_line(session)."""
    parts = [TURN_BEGIN, now_line(now), CAPABILITY_SLOT]
    aw = task.get("awareness")
    if isinstance(aw, str) and aw.strip():
        parts.append(cap_awareness(aw))
    of = task.get("open_failures")
    if isinstance(of, str) and of.strip():
        parts.append(of.strip()[:OPEN_FAILURES_MAX_CHARS])
    if context_text and context_text.strip():
        parts.append(context_text.strip())
    parts.append(TURN_END)
    prompt = str(task.get("prompt") or "")
    return "\n\n".join(parts) + "\n\n" + prompt


def fill_capability(stdin_text: str | None, session) -> str | None:
    if stdin_text is None or CAPABILITY_SLOT not in stdin_text:
        return stdin_text
    return stdin_text.replace(CAPABILITY_SLOT, capability_line(session), 1)


def sizes(system: str, task: dict) -> dict:
    """For tests and `awareness preview chat_prompt`: the parts' sizes in characters."""
    prof = task.get("profile") if isinstance(task.get("profile"), str) else ""
    prof_len = len(prof.strip()[:PROFILE_MAX_CHARS]) + (2 if prof.strip() else 0)
    return {"system": len(system), "system_without_profile": len(system) - prof_len, "profile": prof_len}
