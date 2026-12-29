"""Claude Code PreToolUse hook: the risky-actions check (the design notes,
the design notes).

The worker adds this hook to every Claude session next to the audit hook (`--settings`, see
worker/ask_park.py). Claude Code runs PreToolUse hooks even in bypassPermissions mode
(`--dangerously-skip-permissions`; verified on 2.1.311, the design notes), and
`disableAllHooks: false` in the same settings keeps other settings files from switching it off.

Rules come from a JSON file (`config/risky-actions.json`, override with HARBOR_RISKY_RULES):

    {"version": 1, "agents": ["shelly", "inky"],
     "rules": [{"id": "send-message", "title": "...", "mode": "log" | "block",
                "match": [{"tools": ["Bash"], "pattern": "<regex>"}, {"tools": ["mcp__*__send*"]}]}]}

For each tool call the hook builds one text (Bash: the command; file tools: the path; MCP and
others: the tool name plus the input JSON) and tests every rule whose `agents` match this
session. A match is written to the audit log (`event: "RiskyMatch"`, redacted like every audit
record) and to the run's matches file, which the worker reports to the coordinator (Pilot line in
the task's topic). Mode `log`: the call goes ahead. Mode `block`: exit 2 (Claude Code blocks the
call and shows the reason to the model), unless the run holds an approval grant for exactly this
action (an answered Ask-the owner approval: sha256(tool + "\\n" + text)), which is used once.

Matching (task 0063 review): every rule is tested against the text AND a normalized copy with
quotes and backslashes removed, so `r''m` or `"rm"` read as `rm` (the approval hash still binds
the exact text). A command longer than MAX_TEXT cannot be checked in full, so it counts as a match
for every block-mode rule that covers its tool.

Failure policy: an error before a decision (unreadable rules, bad input) fails OPEN with one
line on stderr, so a broken rules file never stops every session; an unreadable rules file also
writes one incident spool file (service `harbor_risky_hook`, at most one per hour) when the spool
folder exists (`--incidents`), so the owner hears about it. Night 1 shipped every rule in `log`
mode; task 0063 added the block-mode Drive rule.

What this hook is: a tripwire against honest mistakes and simple prompt injections, not a
security boundary. Workers run without a sandbox (accepted by the owner); a determined session can
act through means no pattern sees. Recovery for Drive is Drive's own 30-day trash and version
history. Standard library only, Python 3.9-compatible; run as
`<python> -I <this file> --rules ... --log ... --matches ...`.

It also records the Claude session id when the session calls the Ask tool (`--ask-file`), so
the worker can resume that session even if it had to stop it.
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import sys

_UTC = datetime.timezone.utc  # noqa: UP017 (3.9-compatible)
ASK_TOOL_SUFFIX = "__ask_owner"
MAX_TEXT = 4000
FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "Read")


def _audit_module():
    """The sibling audit_hook.py (append with rotation + redaction), loaded by path: under -I the
    script's directory is not on sys.path."""
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location("_harbor_audit_hook", os.path.join(here, "audit_hook.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def full_text(tool: str, tool_input) -> str:
    """The whole text of a call (action_text is this, cut to MAX_TEXT)."""
    if not isinstance(tool_input, dict):
        return str(tool_input)
    if tool == "Bash":
        return str(tool_input.get("command") or "")
    if tool in FILE_TOOLS:
        return str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if tool == "WebFetch":
        return str(tool_input.get("url") or "")
    body = json.dumps(tool_input, sort_keys=True, ensure_ascii=False, default=str)
    return tool + " " + body


def action_text(tool: str, tool_input) -> str:
    """The text rules are matched against, and (with the tool name) what an approval is bound to."""
    return full_text(tool, tool_input)[:MAX_TEXT]


_QUOTES = {ord("'"): None, ord('"'): None, ord("\\"): None}


def normalized(text: str) -> str:
    """Quotes and backslashes removed: the shell joins `r''m`, `"rm"` and `r\\m` into `rm`."""
    return text.translate(_QUOTES)


def action_hash(tool: str, text: str) -> str:
    return hashlib.sha256((tool + "\n" + text).encode("utf-8")).hexdigest()


def load_rules(path: str) -> tuple[list[dict], list[str]]:
    """(usable rules with compiled patterns, rule-level warnings). Raises on an unreadable file."""
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list):
        raise ValueError("rules file has no 'rules' list")
    default_agents = doc.get("agents") or ["*"]
    out, warnings = [], []
    for r in doc["rules"]:
        try:
            if not isinstance(r, dict) or not r.get("id"):
                raise ValueError("rule without id")
            mode = r.get("mode", "log")
            if mode not in ("log", "block", "off"):
                raise ValueError("mode must be log, block or off")
            if mode == "off":
                continue
            matchers = []
            for m in r.get("match") or []:
                tools = [str(t) for t in (m.get("tools") or ["*"])]
                pat = m.get("pattern")
                matchers.append((tools, re.compile(pat, re.IGNORECASE) if pat else None))
            if not matchers:
                raise ValueError("rule without match")
            out.append(
                {
                    "id": str(r["id"])[:60],
                    "title": str(r.get("title") or r["id"])[:200],
                    "mode": mode,
                    "agents": [str(a) for a in (r.get("agents") or default_agents)],
                    "matchers": matchers,
                }
            )
        except (ValueError, re.error, TypeError, AttributeError) as e:
            warnings.append("rule %r skipped: %s" % (r.get("id") if isinstance(r, dict) else r, e))
    return out, warnings


def applies(rule: dict, agents: list) -> bool:
    return any(fnmatch.fnmatchcase(a, p) for a in agents for p in rule["agents"])


def covers(rule: dict, tool: str) -> bool:
    """True when one of the rule's matchers names this tool (whatever its pattern)."""
    return any(any(fnmatch.fnmatchcase(tool, t) for t in tools) for tools, _rx in rule["matchers"])


def matches(rule: dict, tool: str, text: str) -> bool:
    alt = normalized(text)
    for tools, rx in rule["matchers"]:
        if any(fnmatch.fnmatchcase(tool, t) for t in tools) and (
            rx is None or rx.search(text) or (alt != text and rx.search(alt))
        ):
            return True
    return False


INCIDENT_SERVICE = "harbor_risky_hook"


def rules_incident(spool: str, error: str) -> str | None:
    """One incident spool file (agent_harbor.incidents format v1) saying the rules file could not
    be read; at most one per hour (the id carries the hour). Only when the spool folder exists.
    Never raises."""
    try:
        if not spool or not os.path.isdir(spool):
            return None
        now = datetime.datetime.now(_UTC)
        eid = "risky-hook-rules-unreadable-" + now.strftime("%Y%m%d%H")
        dest = os.path.join(spool, eid + ".json")
        if os.path.exists(dest) or os.path.exists(os.path.join(spool, "done", eid + ".json")):
            return None
        body = {
            "v": 1,
            "id": eid,
            "source": "harbor",
            "service": INCIDENT_SERVICE,
            "severity": "warning",
            "title": "Risky-actions rules unreadable: the check is OFF",
            "message": (
                "The risky-actions hook could not read its rules file, so Shelly and Inky sessions "
                "run without the risky-actions check (fail open). Error: %s" % error[:300]
            ),
            "time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        _write_private(dest, json.dumps(body))  # temp name (not *.json) then rename
        return dest
    except Exception:  # noqa: BLE001 - never stops the hook
        return None


def _grant_available(grants: str | None, h: str) -> bool:
    """A single-use approval for exactly this action in this run."""
    if not grants or not os.path.exists(grants):
        return False
    try:
        with open(grants, encoding="utf-8") as f:
            allowed = set(json.load(f) or [])
    except (OSError, ValueError):
        return False
    if h not in allowed:
        return False
    used = set()
    try:
        with open(grants + ".used", encoding="utf-8") as f:
            used = {line.strip() for line in f}
    except OSError:
        pass
    if h in used:
        return False
    fd = os.open(grants + ".used", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (h + "\n").encode())
    finally:
        os.close(fd)
    return True


def _write_private(path: str, text: str) -> None:
    tmp = path + ".tmp%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def parse_args(argv):
    p = argparse.ArgumentParser(prog="risky_hook", add_help=False)
    p.add_argument("--rules", default="")
    p.add_argument("--log", default="")
    p.add_argument("--matches", default="")
    p.add_argument("--agents", default="")
    p.add_argument("--scope", default="")
    p.add_argument("--task", default="")
    p.add_argument("--kind", default="")
    p.add_argument("--ask-file", default="")
    p.add_argument("--grants", default="")
    p.add_argument("--incidents", default="")
    p.add_argument("--max-bytes", type=int, default=10 * 1024 * 1024)
    p.add_argument("--keep", type=int, default=3)
    return p.parse_args(argv)


def evaluate(event: dict, args, audit) -> tuple[list[dict], str | None]:
    """(match records, block message or None)."""
    tool = str(event.get("tool_name") or "?")
    tool_input = event.get("tool_input")
    if args.ask_file and tool.endswith(ASK_TOOL_SUFFIX) and event.get("session_id"):
        _write_private(args.ask_file + ".session", str(event["session_id"])[:100])
    if not args.rules:
        return [], None
    try:
        rules, warnings = load_rules(args.rules)
    except Exception as e:
        rules_incident(args.incidents, "%s: %s" % (type(e).__name__, e))
        raise
    for w in warnings:
        sys.stderr.write("agent-harbor risky hook: %s\n" % w)
    agents = [a for a in args.agents.split(",") if a]
    text = action_text(tool, tool_input)
    too_long = len(full_text(tool, tool_input)) > MAX_TEXT
    h = action_hash(tool, text)
    recs, block = [], None
    for r in rules:
        if not applies(r, agents):
            continue
        # a call too long to check in full counts as a match for every block rule covering it
        if not (matches(r, tool, text) or (too_long and r["mode"] == "block" and covers(r, tool))):
            continue
        decision = "logged"
        if r["mode"] == "block":
            if _grant_available(args.grants, h):
                decision = "allowed-by-approval"
            else:
                decision = "blocked"
                block = block or (
                    "Agent Harbor risky-actions rule '%s' (%s) blocks this call. If it is really needed, "
                    'ask Owner first with the ask_owner tool: kind "approval", action '
                    '{"tool": %s, "text": <the exact same text>} and a one-line summary. When he '
                    "approves, you are resumed and may run exactly that once."
                    % (r["id"], r["title"], json.dumps(tool))
                )
        recs.append(
            {
                "ts": datetime.datetime.now(_UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "event": "RiskyMatch",
                "rule": r["id"],
                "title": r["title"],
                "mode": r["mode"],
                "decision": decision,
                "agent": agents[0] if agents else "",
                "scope": args.scope,
                "task": int(args.task) if str(args.task).isdigit() else args.task,
                "kind": args.kind,
                "session": event.get("session_id"),
                "permission_mode": event.get("permission_mode"),
                "tool": tool,
                "tool_use_id": event.get("tool_use_id"),
                "excerpt": audit.redact(text)[:300],
            }
        )
    return recs, block


def main(argv=None, stdin=None) -> int:
    block = None
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
        raw = (stdin if stdin is not None else sys.stdin).read()
        event = json.loads(raw) if raw.strip() else {}
        if not isinstance(event, dict):
            raise ValueError("event is not an object")
        audit = _audit_module()
        recs, block = evaluate(event, args, audit)
        for rec in recs:
            line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
            if args.log:
                try:
                    audit.append(args.log, line, max(args.max_bytes, 1024), max(args.keep, 0))
                except OSError as e:
                    sys.stderr.write("agent-harbor risky hook: audit log not written (%s)\n" % e)
            if args.matches:
                fd = os.open(args.matches, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, line.encode("utf-8"))
                finally:
                    os.close(fd)
    except BaseException as e:  # noqa: BLE001 - fail open before a decision (see module doc)
        if isinstance(e, KeyboardInterrupt):
            return 0
        try:
            sys.stderr.write(
                "agent-harbor risky hook: not checked (%s: %s)\n" % (type(e).__name__, str(e)[:200])
            )
        except Exception:  # noqa: BLE001
            pass
        if block is None:
            return 0
    if block is not None:
        sys.stderr.write(block + "\n")
        return 2  # Claude Code: block the tool call, stderr goes to the model
    return 0


if __name__ == "__main__":
    sys.exit(main())
