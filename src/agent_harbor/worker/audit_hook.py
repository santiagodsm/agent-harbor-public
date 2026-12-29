"""Claude Code PreToolUse hook: append one JSON line per tool call to the worker's audit log.

The worker passes this hook to every Claude session it starts (`--settings`, see
worker/session.py), so every Bash command, file edit, MCP call, subagent and read is recorded
with who ran it (agent, scope, task, kind), where (cwd) and in which Claude session:

    {"ts": "...Z", "agent": "shelly", "scope": "personal", "task": 12, "kind": "chat",
     "session": "<claude session id>", "cwd": "...", "tool": "Bash",
     "input": {"command": "uv run pytest -q"}}

Rules:
- Never block the session: always exit 0 and print nothing on stdout. Any failure (bad JSON on
  stdin, unwritable log, full disk) is one line on stderr and the tool call goes ahead
  (fail open: the audit log is a record, not a gate; Claude Code shows hook stderr only in debug).
- Never log secrets: env-like NAME=VALUE pairs whose name looks secret, Authorization/Bearer
  values, URL passwords and well-known token shapes are replaced with [REDACTED]; file contents
  (Write/Edit/NotebookEdit) are never logged, only paths and sizes; every value is truncated.
- Bounded size: at `--max-bytes` the log is rotated to .1 ... .<keep> under an flock.

Standard library only and Python 3.9-compatible (it may run under any python3); invoked as
`<python> -I <this file> --log <path> --agent <name> ...`.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import sys

_UTC = datetime.timezone.utc  # noqa: UP017 (datetime.UTC is 3.11+; this file stays 3.9-compatible)
MAX_FIELD = 2000  # characters kept of any single string value
MAX_INPUT = 4000  # characters of the whole serialized input after truncation
ACCESS_MARKERS = ("HARBOR_ACCESS_", "HARBOR_CATALOG_DIR")  # review round 2: flagged in the log only

_SECRET_NAME = (
    r"[A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|PASS|PWD|KEY"
    r"|CREDENTIALS?|AUTH|SESSION|COOKIE)[A-Za-z0-9_]*"
)
_PATTERNS = [
    # NAME=value / export NAME=value / --name=value with a secret-looking name
    (re.compile(r"(?i)\b(" + _SECRET_NAME + r")=(\"[^\"]*\"|'[^']*'|\S+)"), r"\1=[REDACTED]"),
    # macOS Keychain: security add-generic-password|add-internet-password ... -w SECRET
    # (`-w` as the last word prompts and has no value; only an explicit value is redacted)
    (
        re.compile(
            r"(\bsecurity\s+add-(?:generic|internet)-password\b[^\n|;&]*?\s-w[ \t]*)"
            r"(?!-[A-Za-z]\b)(\"[^\"]*\"|'[^']*'|[^\s|;&]+)"
        ),
        r"\1[REDACTED]",
    ),
    # dscl . -passwd /Users/x OLD NEW (or just NEW): everything after the user record
    (
        re.compile(
            r"(\bdscl\b[^\n|;&]*?\s-passwd\s+(?:\"[^\"]*\"|'[^']*'|[^\s|;&]+))"
            r"((?:[ \t]+(?:\"[^\"]*\"|'[^']*'|[^\s|;&]+)){1,2})"
        ),
        r"\1 [REDACTED]",
    ),
    # curl/wget -u user:pass, --user user:pass, -uuser:pass (user name kept)
    (
        re.compile(
            r"(\b(?:curl|wget)\b[^\n|;&]*?\s(?:-u[ \t]*|--user[ =]|--proxy-user[ =]|-U[ \t]*)"
            r"[\"']?[^\s:\"']*:)([^\s\"']+)"
        ),
        r"\1[REDACTED]",
    ),
    # --token value / --password value / --http-password=value / -adminPassword value style flags.
    # The lookbehind keeps a word like `add-generic-password` from counting as a flag; a
    # /Users/... value is dscl's record path (its passwords are handled above).
    (
        re.compile(
            r"(?i)((?<![\w-])--?(?:[a-z0-9]+-)*[a-z0-9]*"
            r"(?:token|password|passwd|passphrase|secret|api-?key|auth|credentials?)[ =])"
            r"(?!\[REDACTED\]|/Users/)(\"[^\"]*\"|'[^']*'|\S+)"
        ),
        r"\1[REDACTED]",
    ),
    # a bare `-p VALUE` / `-P VALUE` (password flag of sshpass, mysql, zip, 7z, smbclient...).
    # Left alone: numbers (ports, pids), paths, other flags, and commands where -p is not a
    # password (mkdir, ssh/scp ports, git -p, cp/install -p, patch -p1...; mysql `-p db` prompts
    # and its glued -pSECRET is handled above). Over-redaction is the accepted error here.
    (
        re.compile(
            r"((?:^|[|;&(`\n])[ \t]*(?:sudo[ \t]+(?:-\S+[ \t]+)*)?"
            r"(?!(?:[\w.-]*/)*(?:mkdir|ssh|scp|sftp|rsync|git|cp|install|patch|ps|pgrep|pkill|lsof|"
            r"nc|netcat|docker|kubectl|python3?|uv|pip3?|npm|ln|tar|read|xargs|mysql\w*|mariadb\w*)\b)"
            r"[\w./-]+[^\n|;&]*?\s-[pP][ \t]+)"
            r"(?![-/~.]|\d+\b|\[REDACTED\])(\"[^\"]*\"|'[^']*'|[^\s|;&]+)"
        ),
        r"\1[REDACTED]",
    ),
    # mysql/mariadb -pSECRET (password glued to -p; `-p` alone prompts and is left alone)
    (
        re.compile(
            r"(\b(?i:mysql|mysqldump|mysqladmin|mysqlimport|mariadb)[\w-]*\b[^\n|;&]*?\s-p)([^\s\"']+|\"[^\"]*\"|'[^']*')"
        ),
        r"\1[REDACTED]",
    ),
    # sshpass -p SECRET / -pSECRET
    (
        re.compile(r"(\bsshpass\b[^\n|;&]*?\s-p\s*)(\"[^\"]*\"|'[^']*'|\S+)"),
        r"\1[REDACTED]",
    ),
    # JSON "token": "..." / "password": "..." (also with escaped quotes inside a shell string)
    (
        re.compile(
            r"(?i)(\\?\"[A-Za-z0-9_.-]*(?:token|secret|passw(?:or)?d|pwd|api_?key|apikey|auth|credentials?"
            r"|session|cookie)[A-Za-z0-9_.-]*\\?\"\s*:\s*\\?\")((?:[^\"\\]|\\[^\"])*)(\\?\")"
        ),
        r"\1[REDACTED]\3",
    ),
    # HTTP auth headers
    (re.compile(r"(?i)(authorization:\s*(?:bearer|basic|token)?\s*)([^\s\"']+)"), r"\1[REDACTED]"),
    # other credential headers: X-Api-Key:, X-Auth-Token:, Cookie:, Proxy-Authorization: ...
    # (Authorization: is handled above and keeps its scheme)
    (
        re.compile(
            r"(?i)(\b(?:proxy-authorization|cookie|set-cookie|api-?key"
            r"|x-[a-z0-9-]*(?:key|token|secret|auth[a-z]*|session|password|signature)[a-z0-9-]*"
            r"|[a-z0-9-]+-(?:token|api-?key|secret)):[ \t]*)"
            r"(?!\[REDACTED\])([^\r\n\"'\s][^\r\n\"']*)"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]{8,})"), r"\1[REDACTED]"),
    # user:password@host in URLs
    (re.compile(r"(://[^/\s:@]+:)([^@\s/]+)(@)"), r"\1[REDACTED]\3"),
    # well-known token shapes
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}"), "[REDACTED]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"(?<![0-9])\d{6,12}:[A-Za-z0-9_-]{30,}"), "[REDACTED]"),  # Telegram bot token
    (re.compile(r"\bops_[A-Za-z0-9_-]{20,}"), "[REDACTED]"),  # 1Password service account
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
        "[REDACTED]",
    ),
]
_SECRET_KEY = re.compile(
    r"(?i)[A-Za-z0-9_.-]*(?:token|secret|passw(?:or)?d|api_?key|apikey|credentials?)[A-Za-z0-9_.-]*"
)
# Tool inputs whose content is never logged (only the path and the size).
_CONTENT_KEYS = ("content", "new_string", "old_string", "new_source", "edits")


def redact(text: str) -> str:
    for rx, repl in _PATTERNS:
        text = rx.sub(repl, text)
    return text


def _clip_value(key, value, limit: int = MAX_FIELD):
    """A value under a secret-looking key (password, api_key, token...) is never logged."""
    if _SECRET_KEY.fullmatch(str(key)) and value not in (None, ""):
        return "[REDACTED]"
    return _clip(value, limit)


def _clip(value, limit: int = MAX_FIELD):
    if isinstance(value, str):
        v = redact(value)
        return v if len(v) <= limit else v[:limit] + "...[+%d chars]" % (len(v) - limit)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_clip(v, limit) for v in value[:50]]
    if isinstance(value, dict):
        return {str(k)[:100]: _clip_value(k, v, limit) for k, v in list(value.items())[:50]}
    return _clip(str(value), limit)


def summarize_input(tool: str, tool_input) -> dict:
    """What is logged of a tool call's input: everything clipped and redacted, except file contents
    (replaced by their length)."""
    if not isinstance(tool_input, dict):
        return {"value": _clip(tool_input)}
    out = {}
    for k, v in tool_input.items():
        if k in _CONTENT_KEYS:
            out[k + "_chars"] = len(v) if isinstance(v, str) else len(json.dumps(v, default=str))
        else:
            out[k] = _clip_value(k, v)
    text = json.dumps(out, default=str)
    if len(text) > MAX_INPUT:
        return {"truncated": redact(text[:MAX_INPUT])}
    return out


def build_record(event: dict, args) -> dict:
    tool = str(event.get("tool_name") or "?")
    rec = {
        "ts": datetime.datetime.now(_UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "agent": args.agent,
        "scope": args.scope,
        "task": args.task,
        "kind": args.kind,
        "session": event.get("session_id"),
        "cwd": event.get("cwd"),
        "event": event.get("hook_event_name"),
        "tool": tool,
        "tool_use_id": event.get("tool_use_id"),
        "input": summarize_input(tool, event.get("tool_input")),
    }
    # review round 2 (finding 4): a Bash command that names the access env flags or the catalog
    # path could bypass the A4b guards (same user, no sandbox). Logged with a marker, never blocked.
    if tool == "Bash" and isinstance(event.get("tool_input"), dict):
        cmd = str(event["tool_input"].get("command") or "")
        if any(m in cmd for m in ACCESS_MARKERS):
            rec["access_bypass_suspect"] = True
    if event.get("agent_id"):  # inside a subagent
        rec["subagent"] = str(event.get("agent_type") or event.get("agent_id"))[:100]
    return rec


def _rotate(path: str, keep: int) -> None:
    for i in range(keep - 1, 0, -1):
        src = "%s.%d" % (path, i)
        if os.path.exists(src):
            os.replace(src, "%s.%d" % (path, i + 1))
    os.replace(path, path + ".1")


def append(path: str, line: str, max_bytes: int, keep: int) -> None:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, mode=0o700, exist_ok=True)
    lock_fd = os.open(path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            if keep > 0 and os.path.getsize(path) >= max_bytes:
                _rotate(path, keep)
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    finally:
        os.close(lock_fd)


def parse_args(argv):
    p = argparse.ArgumentParser(prog="audit_hook", add_help=False)
    p.add_argument("--log", required=True)
    p.add_argument("--agent", default="")
    p.add_argument("--scope", default="")
    p.add_argument("--task", default=None)
    p.add_argument("--kind", default="")
    p.add_argument("--max-bytes", type=int, default=10 * 1024 * 1024)
    p.add_argument("--keep", type=int, default=3)
    return p.parse_args(argv)


def main(argv=None, stdin=None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
        raw = (stdin if stdin is not None else sys.stdin).read()
        try:
            event = json.loads(raw) if raw.strip() else {}
            if not isinstance(event, dict):
                event = {"tool_input": event}
        except ValueError:
            event = {"tool_name": "?", "tool_input": {"unparsed": raw[:500]}}
        task = args.task
        if task is not None and str(task).isdigit():
            task = int(task)
        args.task = task
        line = json.dumps(build_record(event, args), ensure_ascii=False, default=str) + "\n"
        append(args.log, line, max(args.max_bytes, 1024), max(args.keep, 0))
    except BaseException as e:  # noqa: BLE001 - fail open, whatever happened
        if isinstance(e, KeyboardInterrupt):
            return 0
        try:
            msg = "agent-harbor audit hook: not logged (%s: %s)\n" % (type(e).__name__, str(e)[:200])
            sys.stderr.write(msg)
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
