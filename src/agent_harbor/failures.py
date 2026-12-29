"""Failure records, the cause classifier and the failure hooks (handoff 2026-10-29 section 5 item 1;
contract written by N0 0099, filled by F1 0100; F2 0101 and F3 0102 hang off the hooks).

Contract (signatures fixed):

    CauseClass                                  the cause classes of item 1.2 (= run_failure.cause_class)
    record(c, *, person, scope, caller, owner, origin, **fields) -> Result
                                                one `run_failure` row (migration 0038); `fields` are
                                                its columns (task_id, execution_id, job_id, run_id,
                                                request, model, turns_used, turn_limit, cost_usd,
                                                duration_s, tools_tried, error_subtype, error_text,
                                                exit_code, last_message, attempt, parent_failure_id,
                                                original_task_id, replan_depth, ...). Result.data
                                                {"failure_id": n, "existing": bool}. Idempotent per
                                                execution_id and per run_id (a replayed completion
                                                or a repeated hook never writes a second row).
    classify(record) -> CauseClass              plain code (item 1.2); `record` is a run_failure
                                                row or dict. The model diagnosis step is F2's.
    error_signature(cause, error_text, tool) -> str
                                                sha256 hex of cause + normalized error + failing tool
                                                (ids, numbers and timestamps stripped).

Hooks (every handler is plain code, quick, and never raises out):

    FailureEvent                                what failed (origin, person, scope, caller, owner,
                                                ids, error, the worker's report). `failure_id` is
                                                set by fire() once the record exists.
    on_failure(fn)                              register fn(ctx, event) at runtime (tests, F2)
    HANDLERS                                    built-in handlers by module path, resolved on each
                                                fire: F1's record writer FIRST, then F2's replan
                                                and F3's job repair
    fire(ctx, event) -> int                     record first, then every other handler with
                                                dataclasses.replace(event, failure_id=<id>)
    coordinator_failed(co, agent_id, info, error, report)
                                                THE one call in coordinator/service.py's failure path
    job_run_failed(db, run_id, job_id, error, status)
                                                called by EngineStore.finish_run after a failed run

One failure, one row: a job step's task failure (coordinator) and its job run failure
(finish_run) are merged into the same row, whichever arrives first; both events fire with the
same `failure_id` (F3 acts on origin 'job', F2 on the others).

Chat lines (item 1.4): `first_line(...)` / `failed_reply(...)` build what the coordinator posts:
"I ran out of steps on this (8 of 8). Checking why and trying another way." while the `replan`
switch is on and the class is one F2 acts on; otherwise the final line (what it tried, the cause,
[Show details]). F2 posts the outcome line itself, or calls `post_final(co, failure_id)` when the
replans are exhausted.

Engine ops (engine/ops.py DELEGATED; catalog: Shelly, personal scopes): `failure_list`,
`failure_get`, scope-bound. The ops policy also lists Inky, but the engine tool itself is not
enabled for Inky (tools/engine/manifest.json agents: shelly, family:*), so Inky has no failure
ops today (integration 0117 note; widening the engine tool is a separate decision).
Telegram: gateway/failures_command.py. CLI: `agent-harbor failures`.

No secrets: tools_tried holds tool names (+ a plain subcommand word) with counts, never
arguments. Standard library only at import (the worker, the MCP server and the coordinator import
it); pydantic is loaded lazily for ARGS.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from agent_harbor.awareness._contract import Result, not_available
from agent_harbor.claude_result import is_login_error

log = logging.getLogger("agent_harbor.failures")

AVAILABLE_OPS: frozenset[str] = frozenset({"failure_list", "failure_get"})
PREVIEW_KINDS: frozenset[str] = frozenset({"failure_classify"})
SWITCH = "replan"  # awareness/switches.py: the replan path (F2) honours it; records are always written


class CauseClass(StrEnum):
    """= migration 0038 run_failure.cause_class."""

    TRANSIENT = "transient"
    TURN_LIMIT = "turn_limit"
    MISSING_CAPABILITY = "missing_capability"
    BAD_INPUT = "bad_input"
    NEEDS_SETUP = "needs_setup"
    PERMISSION = "permission"
    BUDGET = "budget"
    BUG = "bug"
    UNKNOWN = "unknown"
    LOGIN_EXPIRED = "login_expired"  # task 0127 (migration 0051): Claude Code logged out on a machine


ORIGINS = ("chat", "act", "run", "job", "local", "engine", "preview", "other")  # = run_failure.origin
STATUSES = ("open", "retrying", "diagnosing", "parked", "rerun", "resolved", "gave_up", "dropped")
REQUEST_CAP = 2000
ERROR_CAP = 1000
LAST_MESSAGE_CAP = 1000
TOOLS_CAP = 30  # distinct tool names kept per record
TOOL_NAME_CAP = 80
LIST_DEFAULT = 10
# classes F2 acts on automatically (retry, diagnose, park, ask, rerun next day); the others are told
REPLANNED = frozenset(
    {
        CauseClass.TRANSIENT,
        CauseClass.TURN_LIMIT,
        CauseClass.NEEDS_SETUP,
        CauseClass.BAD_INPUT,
        CauseClass.BUDGET,
        CauseClass.MISSING_CAPABILITY,
    }
)

REPLAN_ORIGINS = frozenset({"chat", "act", "run"})

_COLUMNS = (
    "agent_id",
    "task_id",
    "execution_id",
    "job_id",
    "run_id",
    "conversation_id",
    "task_kind",
    "request",
    "model",
    "turns_used",
    "turn_limit",
    "cost_usd",
    "duration_s",
    "tools_tried",
    "error_subtype",
    "error_text",
    "exit_code",
    "last_message",
    "cause_class",
    "error_signature",
    "diagnosis",
    "diagnosis_task_id",
    "next_action",
    "next_action_at",
    "park_condition",
    "status",
    "attempt",
    "replan_depth",
    "parent_failure_id",
    "original_task_id",
    "rerun_task_id",
    "build_task_id",
    "told_at",
    "resolved_at",
)


def _conn(c) -> sqlite3.Connection:
    return getattr(c, "conn", c)


def _now(c) -> str:
    now = getattr(c, "now", None)
    if callable(now):
        return now()
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _write(c, sql: str, args: tuple) -> sqlite3.Cursor:
    """One write: inside the Database's (re-entrant) transaction, or on a bare connection."""
    tx = getattr(c, "tx", None)
    if callable(tx):
        with tx() as conn:
            return conn.execute(sql, args)
    return c.execute(sql, args)


def _row(c, sql: str, args: tuple = ()):
    return _conn(c).execute(sql, args).fetchone()


def _rows(c, sql: str, args: tuple = ()) -> list:
    return _conn(c).execute(sql, args).fetchall()


def _get(rec, key: str, default=None):
    if rec is None:
        return default
    try:
        v = rec[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


# ---- tool names (no arguments, ever) ---------------------------------------------------------------

# Tools whose first word after the program name is a plain subcommand worth keeping ("harbor-mail
# recent"). Anything else keeps only the program name. A subcommand is kept only when it is a plain
# lowercase word (no digits, paths, quotes or '=') so no id, address or secret can slip through.
_SUBCOMMAND_TOOLS = ("git", "gh", "uv", "npm", "brew", "launchctl", "tailscale", "docker", "osascript")
_SUBWORD = re.compile(r"[a-z][a-z-]{0,30}")
_ENV_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PROGRAM = re.compile(r"[A-Za-z0-9_.+-]{1,60}")


_WORD = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|[^\s'"]+""")


def _split_words(seg: str) -> list[str]:
    """Shell-like words of one segment (quotes removed) for naming its program; never run.
    0117 I2 fix h: no shlex on the coordinator side (Rule 1 static check)."""
    out: list[str] = []
    for w in _WORD.findall(seg):
        if len(w) >= 2 and w[0] == w[-1] and w[0] in "'\"":
            w = w[1:-1]
        out.append(w)
    return out


def command_tools(command: str) -> list[str]:
    """Program names (+ a plain subcommand for harbor-* and a few CLIs) of each segment of a shell
    command line. `cd x && harbor-mail read --id 5 | head` -> ['cd', 'harbor-mail read', 'head']."""
    out: list[str] = []
    for seg in re.split(r"&&|\|\||[;|\n]", str(command or ""))[:20]:
        words = _split_words(seg)
        while words and _ENV_ASSIGN.match(words[0]):
            words = words[1:]
        while words and words[0] in ("sudo", "env", "exec", "time", "nohup", "command"):
            words = words[1:]
        if not words:
            continue
        prog = words[0].rsplit("/", 1)[-1]
        if not _PROGRAM.fullmatch(prog):
            continue
        name = prog
        if (prog.startswith("harbor-") or prog in _SUBCOMMAND_TOOLS) and len(words) > 1:
            if _SUBWORD.fullmatch(words[1]):
                name = f"{prog} {words[1]}"
        out.append(name[:TOOL_NAME_CAP])
    return out


def tool_names(tool: str | None, tool_input=None) -> list[str]:
    """Names for one tool call (audit hook record or audit_event row): Bash -> its programs,
    mcp__<server>__<tool> -> '<server>.<tool>' (+ the engine op name), others -> the tool name."""
    tool = str(tool or "").strip()
    if not tool:
        return []
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash":
        return command_tools(str(inp.get("command") or "")) or ["Bash"]
    if tool.startswith("mcp__"):
        parts = tool.split("__")
        name = ".".join(p for p in parts[1:3] if p) or tool
        op = inp.get("op") or inp.get("operation")
        if isinstance(op, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", op):
            name += f" {op}"
        return [name[:TOOL_NAME_CAP]]
    return [tool[:TOOL_NAME_CAP]] if _PROGRAM.fullmatch(tool) else []


def count_tools(names: Iterable[str]) -> list[dict]:
    """[{"name", "count"}] in first-use order, at most TOOLS_CAP names."""
    counts: dict[str, int] = {}
    for n in names:
        if not n:
            continue
        if n not in counts and len(counts) >= TOOLS_CAP:
            continue
        counts[n] = counts.get(n, 0) + 1
    return [{"name": k, "count": v} for k, v in counts.items()]


def merge_tools(*lists) -> list[dict]:
    counts: dict[str, int] = {}
    for lst in lists:
        for t in lst or ():
            if not isinstance(t, dict):
                continue
            name = str(t.get("name") or "")[:TOOL_NAME_CAP]
            try:
                n = max(0, int(t.get("count") or 0))
            except (TypeError, ValueError):
                continue
            if not name or not n or (name not in counts and len(counts) >= TOOLS_CAP):
                continue
            counts[name] = counts.get(name, 0) + n
    return [{"name": k, "count": v} for k, v in counts.items()]


_AUDIT_TOOL_PREFIXES = ("tool.", "engine.", "mcp.", "cli.")


def tools_from_audit(
    c, task_id: int | None, since: str | None = None, until: str | None = None
) -> list[dict]:
    """Tools tried in one execution, from `audit_event` rows of that task (entity 'task:<id>')
    between the lease and the end: engine ops (`engine.<op>`) and tool rows (`tool.*`, or any row
    whose metadata names a `tool` / `command`). Names and counts only, never arguments."""
    if task_id is None:
        return []
    sql = "SELECT operation, metadata FROM audit_event WHERE entity=?"
    args: list = [f"task:{int(task_id)}"]
    if since:
        sql += " AND ts>=?"
        args.append(since)
    if until:
        sql += " AND ts<=?"
        args.append(until)
    names: list[str] = []
    try:
        rows = _rows(c, sql + " ORDER BY id LIMIT 2000", tuple(args))
    except sqlite3.Error:
        return []
    for r in rows:
        op = str(r[0] or "")
        try:
            meta = json.loads(r[1]) if r[1] else {}
        except (TypeError, ValueError):
            meta = {}
        meta = meta if isinstance(meta, dict) else {}
        if meta.get("tool") or meta.get("command"):
            tool = meta.get("tool") or "Bash"
            names.extend(tool_names(tool, {"command": meta.get("command"), "op": meta.get("op")}))
        elif op.startswith("engine."):
            name = op.split(".", 1)[1]
            if re.fullmatch(r"[a-z_][a-z0-9_]{0,40}", name):
                names.append(f"engine {name}")
        elif op.startswith(_AUDIT_TOOL_PREFIXES):
            name = op.split(".", 1)[1]
            if _PROGRAM.fullmatch(name):
                names.append(name)
    return count_tools(names)


def tools_text(tools, limit: int = 6) -> str:
    items = [t for t in (tools or []) if isinstance(t, dict) and t.get("name")]
    if not items:
        return "no tools"
    shown = ", ".join(f"{t['name']} ({int(t.get('count') or 1)})" for t in items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


# ---- the classifier (plain code, item 1.2) ---------------------------------------------------------

_P = lambda *xs: re.compile("|".join(xs), re.IGNORECASE)  # noqa: E731
_TURNS = _P(r"\berror_max_turns\b", r"max(imum)?[ _-]?(number of )?turns", r"ran out of (steps|turns)")
_BUDGET = _P(
    r"error_max_budget",
    r"max[ _-]?budget",
    r"budget (is )?(exhausted|exceeded|reached|hit)",
    r"over (the )?(engine )?budget",
    r"engine budget",
    r"spending limit",
)
_SETUP = _P(
    r"\bnot set up\b",
    r"needs? (the )?setup",
    r"helper_too_old",
    r"helper (is )?too old",
    r"not_authorized",
    r"not authori[sz]ed",
    r"\btcc\b",
    r"operation not permitted",
    r"full disk access",
    r"switch \S+ is off",
    r"is switched off",
    r"version[ _]mismatch",
    r"refusing to run",
    r"claude --version reports",
    r"claude code \S+ is installed",
    r"\bexit(ed)?( code| status)? 3\b",
    r"no such file or directory: '?/\S*claude",
)
_PERMISSION = _P(
    r"approval (was )?(rejected|declined|denied)",
    r"he (said|tapped) no",
    r"\brejected by owner\b",
    r"access (setting )?(is )?(off|read[- ]only|read)\b",
    r"refused \(access",
    r"\bexit(ed)?( code| status)? 4\b",
    r"not enabled for",
    r"project folder refused",
    r"not allowed",
)
_TRANSIENT = _P(
    r"usage limit",
    r"rate[ _-]?limit",
    r"hit your limit",
    r"limit (reached|will reset)",
    r"resets? (at )?\d",
    r"\b429\b",
    r"overloaded",
    r"\b5\d\d\b( server)? error",
    r"\b(500|502|503|504|529)\b",
    r"internal server error",
    r"service unavailable",
    r"bad gateway",
    r"timed? ?out",
    r"timeout",
    r"lease lost",
    r"without json output",
    r"connection (reset|refused|aborted|error)",
    r"network",
    r"temporar(il)?y",
    r"try again later",
    r"econn",
    r"api error",
    r"\bexit(ed)?( code| status)? 5\b",
)
_BAD_INPUT = _P(
    r"ambiguous",
    r"more than one \S+ matches",
    r"unknown recipient",
    r"no such (contact|recipient|person|email|message)",
    r"which one did you mean",
    r"bad arguments",
    r"could not find (the |a |any )?(contact|recipient|email|message)",
    r"\bexit(ed)?( code| status)? [26]\b",
)
_BUG = _P(
    r"traceback \(most recent call last\)",
    r"\b[A-Z][A-Za-z]*(Error|Exception): ",
    r"\bsqlite3\.",
    r"assertionerror",
)


def classify(record) -> CauseClass:
    """The cause class of a failure record by plain code (order matters: the most specific first).
    `record`: a run_failure row or a dict with error_subtype, error_text, exit_code (and optionally
    last_message). Never raises."""
    subtype = str(_get(record, "error_subtype", "") or "")
    text = str(_get(record, "error_text", "") or "")
    last = str(_get(record, "last_message", "") or "")
    try:
        exit_code = int(_get(record, "exit_code")) if _get(record, "exit_code") is not None else None
    except (TypeError, ValueError):
        exit_code = None
    blob = f"{subtype}\n{text}"
    # task 0127: first, because a login failure also matches the generic exception pattern
    # ("TriageError: ...") and read as "a bug in Agent Harbor"
    # review r1: only Claude Code's own words in Claude Code's output (session_error's prefixes, or a
    # run report with an error subtype); never the last message (model output) or another system's login
    if is_login_error(text, from_claude=bool(subtype.strip())):
        return CauseClass.LOGIN_EXPIRED
    if _TURNS.search(subtype) or _TURNS.search(text):
        return CauseClass.TURN_LIMIT
    if _BUDGET.search(blob):
        return CauseClass.BUDGET
    if exit_code == 3 or _SETUP.search(blob):
        return CauseClass.NEEDS_SETUP
    if exit_code == 4 or _PERMISSION.search(blob):
        return CauseClass.PERMISSION
    if _TRANSIENT.search(blob) or (not text.strip() and _TRANSIENT.search(last)):
        return CauseClass.TRANSIENT
    if exit_code in (2, 6) or _BAD_INPUT.search(blob):
        return CauseClass.BAD_INPUT
    if _BUG.search(blob):
        return CauseClass.BUG
    return CauseClass.UNKNOWN


_NOISE = (
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I), "<id>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?\b"), "<ts>"),
    (re.compile(r"\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\d+(\.\d+)?"), "<n>"),
    (re.compile(r"\s+"), " "),
)


def error_signature(cause: str | CauseClass, error_text: str | None, tool: str | None = None) -> str:
    """The same-error rule's key (item 1.2): cause class + normalized last error + failing tool,
    with ids, hex, numbers and timestamps stripped. Plain code, filled in N0."""
    text = (error_text or "").strip().lower()[:ERROR_CAP]
    for rx, repl in _NOISE:
        text = rx.sub(repl, text)
    c = cause.value if isinstance(cause, CauseClass) else str(cause or "")
    raw = f"{c}|{text.strip()}|{(tool or '').strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def failing_tool(tools, report: dict | None = None) -> str | None:
    """The tool the signature names: the worker's last tool call, else the most used tool."""
    last = (report or {}).get("last_tool")
    if isinstance(last, str) and last.strip():
        return last.strip()[:TOOL_NAME_CAP]
    items = [t for t in (tools or []) if isinstance(t, dict) and t.get("name")]
    if not items:
        return None
    return max(items, key=lambda t: int(t.get("count") or 0))["name"]


# ---- the record ------------------------------------------------------------------------------------


def _clip(v, cap: int):
    return None if v is None else str(v)[:cap]


def _existing(c, *, execution_id=None, run_id=None):
    if execution_id is not None:
        r = _row(
            c,
            "SELECT * FROM run_failure WHERE execution_id=? ORDER BY failure_id LIMIT 1",
            (int(execution_id),),
        )
        if r is not None:
            return r
    if run_id is not None:
        return _row(c, "SELECT * FROM run_failure WHERE run_id=? ORDER BY failure_id LIMIT 1", (int(run_id),))
    return None


def record(c, *, person: str, scope: str, caller: str, owner: str, origin: str, **fields) -> Result:
    """Write one run_failure row (plain code). `c`: sqlite3 connection or the Database.
    cause_class and error_signature are computed when not given. Idempotent per execution_id and
    per run_id. Never raises for bad fields: unknown keys are refused in the Result."""
    if c is None:
        return Result(False, "failures.record: no database")
    unknown = sorted(set(fields) - set(_COLUMNS))
    if unknown:
        return Result(False, f"failures.record: unknown fields {', '.join(unknown)}")
    if origin not in ORIGINS:
        origin = "other"
    if not scope or not caller or not owner:
        return Result(False, "failures.record: person, scope, caller and owner are required")
    person = person or owner
    prev = _existing(c, execution_id=fields.get("execution_id"), run_id=fields.get("run_id"))
    if prev is not None:
        return Result(
            True,
            f"failure {prev['failure_id']} already recorded",
            {"failure_id": int(prev["failure_id"]), "existing": True},
        )
    f = dict(fields)
    tools = f.get("tools_tried")
    if isinstance(tools, str):
        try:
            tools = json.loads(tools)
        except ValueError:
            tools = []
    tools = merge_tools(tools if isinstance(tools, list) else [])
    f["tools_tried"] = json.dumps(tools, sort_keys=True)
    f["request"] = _clip(f.get("request") or "", REQUEST_CAP)
    f["error_text"] = _clip(f.get("error_text"), ERROR_CAP)
    f["last_message"] = _clip(f.get("last_message"), LAST_MESSAGE_CAP)
    if isinstance(f.get("diagnosis"), dict):
        f["diagnosis"] = json.dumps(f["diagnosis"], sort_keys=True)
    cause = f.get("cause_class") or classify(f)
    f["cause_class"] = CauseClass(cause).value if cause in set(CauseClass) else CauseClass.UNKNOWN.value
    if not f.get("error_signature"):
        f["error_signature"] = error_signature(
            f["cause_class"], f.get("error_text") or f.get("error_subtype"), failing_tool(tools)
        )
    if f.get("status") not in STATUSES:
        f.pop("status", None)
    now = _now(c)
    cols = ["caller", "scope", "owner", "person", "origin", *f.keys(), "created_at", "updated_at"]
    vals = [caller, scope, owner, person, origin, *f.values(), now, now]
    try:
        cur = _write(
            c,
            f"INSERT INTO run_failure ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            tuple(vals),
        )
    except sqlite3.Error as e:
        log.warning("run_failure not written: %s", e)
        return Result(False, f"failures.record: {type(e).__name__}: {e}"[:300])
    fid = int(cur.lastrowid)
    return Result(
        True, f"failure {fid} recorded ({f['cause_class']})", {"failure_id": fid, "existing": False}
    )


def update(c, failure_id: int, **fields) -> bool:
    """Change columns of one record (F2: next_action, status, rerun_task_id, diagnosis...)."""
    bad = set(fields) - set(_COLUMNS)
    if bad or not fields:
        raise ValueError(f"unknown run_failure fields: {sorted(bad)}")
    if isinstance(fields.get("diagnosis"), dict):
        fields["diagnosis"] = json.dumps(fields["diagnosis"], sort_keys=True)
    sets = ", ".join(f"{k}=?" for k in fields)
    cur = _write(
        c,
        f"UPDATE run_failure SET {sets}, updated_at=? WHERE failure_id=?",
        (*fields.values(), _now(c), int(failure_id)),
    )
    return cur.rowcount == 1


def get(c, failure_id: int):
    return _row(c, "SELECT * FROM run_failure WHERE failure_id=?", (int(failure_id),))


def for_execution(c, execution_id: int | None):
    if execution_id is None:
        return None
    return _row(c, "SELECT * FROM run_failure WHERE execution_id=?", (int(execution_id),))


def tools_of(rec) -> list[dict]:
    try:
        v = json.loads(_get(rec, "tools_tried", "[]") or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


# ---- hooks -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FailureEvent:
    origin: str  # one of ORIGINS
    person: str | None  # resolved once from the scope (profile.person_of_scope), None if unknown
    scope: str
    caller: str  # the agent's stable name, or 'engine'
    owner: str
    agent_id: str | None = None
    task_id: int | None = None
    execution_id: int | None = None
    job_id: int | None = None
    run_id: int | None = None
    conversation_id: int | None = None
    task_kind: str | None = None
    error: str | None = None
    job_status: str | None = None  # job runs: the job's new status if it changed ('failing')
    report: dict = field(default_factory=dict)  # the worker's report (may be empty)
    failure_id: int | None = None  # F1 0100: set by fire() after the record is written


Handler = Callable[[object, FailureEvent], object]
# (module, function): resolved on each fire; a missing module or function is skipped.
HANDLERS: tuple[tuple[str, str], ...] = (
    ("agent_harbor.failures", "record_from_event"),  # F1: writes the run_failure row (first)
    ("agent_harbor.replan", "on_failure"),  # F2: classify -> retry / diagnose / build / park
    ("agent_harbor.job_repair", "on_job_failure"),  # F3: job runs only (origin 'job')
    ("agent_harbor.login_outage", "on_failure"),  # 0127: login_expired -> one alert, pause, probe
    ("agent_harbor.login_outage", "on_job_stopped"),  # 0127: a job that went 'failing' is told once
)
_RUNTIME: list[Handler] = []


def on_failure(fn: Handler) -> Handler:
    """Register a handler at runtime (tests; F2 may also use it). Returns fn (decorator use)."""
    if fn not in _RUNTIME:
        _RUNTIME.append(fn)
    return fn


def clear_runtime_handlers() -> None:
    _RUNTIME.clear()


def _task_job_run(c, task_id: int | None):
    """(job_id, run_id) of the job run a task belongs to (an engine step), or (None, None)."""
    if task_id is None:
        return None, None
    try:
        r = _row(
            c,
            "SELECT job_id, run_id FROM job_run WHERE task_id=? ORDER BY run_id DESC LIMIT 1",
            (int(task_id),),
        )
        if r is None:
            r = _row(
                c,
                "SELECT job_id, run_id FROM engine_task WHERE task_id=? AND run_id IS NOT NULL",
                (int(task_id),),
            )
    except sqlite3.Error:
        return None, None
    return (int(r[0]), int(r[1])) if r is not None and r[1] is not None else (None, None)


def _run_task(c, run_id: int) -> int | None:
    try:
        r = _row(c, "SELECT task_id FROM job_run WHERE run_id=?", (int(run_id),))
        if r is not None and r[0] is not None:
            return int(r[0])
        r = _row(
            c, "SELECT task_id FROM engine_task WHERE run_id=? ORDER BY task_id DESC LIMIT 1", (int(run_id),)
        )
    except sqlite3.Error:
        return None
    return int(r[0]) if r is not None else None


def _lineage(c, task_id: int | None) -> dict:
    """attempt, parent_failure_id, original_task_id, replan_depth from earlier records of this
    request: the latest record of the same task (a /retry) or of the task this one reruns."""
    if task_id is None:
        return {}
    prev = _row(
        c,
        "SELECT * FROM run_failure WHERE task_id=? OR rerun_task_id=? ORDER BY failure_id DESC LIMIT 1",
        (int(task_id), int(task_id)),
    )
    if prev is None:
        t = _row(c, "SELECT parent_task_id FROM task WHERE task_id=?", (int(task_id),))
        parent = int(t[0]) if t is not None and t[0] is not None else None
        prev = (
            _row(c, "SELECT * FROM run_failure WHERE task_id=? ORDER BY failure_id DESC LIMIT 1", (parent,))
            if parent is not None
            else None
        )
    if prev is None:
        return {"original_task_id": int(task_id)}
    rerun = prev["task_id"] != task_id
    return {
        "attempt": int(prev["attempt"] or 1) + 1,
        "parent_failure_id": int(prev["failure_id"]),
        "original_task_id": int(prev["original_task_id"] or prev["task_id"] or task_id),
        "replan_depth": int(prev["replan_depth"] or 0) + (1 if rerun else 0),
    }


def _request_of(c, origin: str, t, job) -> str:
    """The request text: his words for chat/act/run/local; an engine step's prompt can hold T3
    text (mail, pages), so engine steps and job runs keep only the job's title."""
    if origin in ("job", "engine"):
        if job is not None:
            return f"job {job['job_id']}: {job['title']}"
        cls = _get(t, "capability_class") or _get(t, "required_capability") or "engine"
        return f"engine step ({cls})"
    return str(_get(t, "prompt", "") or "")


def _num(v, kind=float):
    try:
        return None if v is None else kind(v)
    except (TypeError, ValueError):
        return None


def record_from_event(ctx, event: FailureEvent) -> int | None:
    """F1: turn the event (plus the worker's report) into a run_failure row; returns its id.
    A job step's task failure and its job run failure share one row (merged either way)."""
    db = getattr(ctx, "db", ctx)
    if db is None:
        return None
    if event.failure_id is not None:  # the caller already wrote the record (0117: no second row)
        return int(event.failure_id)
    rep = event.report if isinstance(event.report, dict) else {}
    fr = rep.get("failure") if isinstance(rep.get("failure"), dict) else {}
    if event.origin == "job":
        return _record_job(db, event)
    task_id = event.task_id
    t = _row(db, "SELECT * FROM task WHERE task_id=?", (int(task_id),)) if task_id is not None else None
    ex = (
        _row(db, "SELECT * FROM execution WHERE execution_id=?", (int(event.execution_id),))
        if event.execution_id is not None
        else None
    )
    job_id, run_id = _task_job_run(db, task_id)
    prev = for_execution(db, event.execution_id)
    if prev is not None:
        return int(prev["failure_id"])
    if run_id is not None:  # the job run failed first: fill in this execution's facts
        jrec = _row(db, "SELECT * FROM run_failure WHERE run_id=? AND execution_id IS NULL", (run_id,))
        if jrec is not None:
            update(db, jrec["failure_id"], **_execution_fields(db, event, t, ex, fr, rep))
            return int(jrec["failure_id"])
    job = _row(db, "SELECT * FROM job WHERE job_id=?", (job_id,)) if job_id is not None else None
    origin = event.origin if event.origin in ORIGINS else "other"
    if job_id is not None and origin in ("chat", "other"):
        origin = "engine"
    fields = _execution_fields(db, event, t, ex, fr, rep)
    fields.update(_lineage(db, task_id))
    fields["request"] = _request_of(db, origin, t, job)
    fields["conversation_id"] = event.conversation_id or _get(t, "conversation_id")
    if job_id is not None:
        fields.update(job_id=job_id, run_id=run_id)
    res = record(
        db,
        person=event.person or event.owner,
        scope=event.scope,
        caller=event.caller,
        owner=event.owner,
        origin=origin,
        **{k: v for k, v in fields.items() if v is not None},
    )
    return res.data.get("failure_id") if res.ok else None


def _execution_fields(db, event: FailureEvent, t, ex, fr: dict, rep: dict) -> dict:
    """The columns an execution contributes (the worker's report first, then the coordinator's
    execution row). Tools: the worker's audit-log counts merged with audit_event rows."""
    error = event.error or _get(ex, "error") or _get(t, "error")
    since = _get(ex, "leased_at")
    until = _get(ex, "ended_at")
    tools = merge_tools(fr.get("tools") or [], tools_from_audit(db, event.task_id, since, until))
    dur = _num(rep.get("duration_ms")) or _num(_get(ex, "duration_ms"))
    turns = (
        _num(fr.get("num_turns"), int) or _num(rep.get("num_turns"), int) or _num(_get(ex, "num_turns"), int)
    )
    out = {
        "agent_id": event.agent_id or _get(ex, "agent_id"),
        "task_id": event.task_id,
        "execution_id": event.execution_id,
        "task_kind": event.task_kind or _get(t, "kind"),
        "model": rep.get("model") or _get(ex, "model"),
        "turns_used": turns,
        "turn_limit": _num(fr.get("turn_limit"), int),
        "cost_usd": _num(rep.get("cost_usd"))
        if rep.get("cost_usd") is not None
        else _num(_get(ex, "cost_usd")),
        "duration_s": None if dur is None else round(dur / 1000.0, 3),
        "tools_tried": tools,
        "error_subtype": _clip(fr.get("subtype") or fr.get("terminal_reason"), 100),
        "error_text": _clip(error, ERROR_CAP),
        "exit_code": _num(fr.get("exit_code"), int),
        "last_message": _clip(fr.get("last_message"), LAST_MESSAGE_CAP),
    }
    rec = {k: v for k, v in out.items() if v is not None}
    cause = classify(rec)
    rec["cause_class"] = cause.value
    rec["error_signature"] = error_signature(
        cause, rec.get("error_text") or rec.get("error_subtype"), failing_tool(tools, fr)
    )
    rec["tools_tried"] = json.dumps(tools, sort_keys=True)
    return rec


def _record_job(db, event: FailureEvent) -> int | None:
    run_id = event.run_id
    prev = _existing(db, run_id=run_id)
    if prev is not None:
        return int(prev["failure_id"])
    task_id = _run_task(db, run_id) if run_id is not None else None
    if task_id is not None:  # the step's task failed first: link that row to this run
        trec = _row(
            db,
            "SELECT * FROM run_failure WHERE task_id=? AND run_id IS NULL ORDER BY failure_id DESC LIMIT 1",
            (task_id,),
        )
        if trec is not None:
            update(db, trec["failure_id"], job_id=event.job_id, run_id=run_id)
            return int(trec["failure_id"])
    job = _row(db, "SELECT * FROM job WHERE job_id=?", (event.job_id,)) if event.job_id is not None else None
    run = _row(db, "SELECT * FROM job_run WHERE run_id=?", (run_id,)) if run_id is not None else None
    dur = None
    if run is not None and run["fired_at"] and run["finished_at"]:
        try:
            a = datetime.fromisoformat(str(run["fired_at"]).replace("Z", "+00:00"))
            b = datetime.fromisoformat(str(run["finished_at"]).replace("Z", "+00:00"))
            dur = round((b - a).total_seconds(), 3)
        except ValueError:
            dur = None
    error = event.error or _get(run, "error")
    attempt = 1
    if event.job_id is not None:
        n = _row(db, "SELECT COUNT(*) FROM run_failure WHERE job_id=?", (event.job_id,))
        attempt = int(n[0]) + 1 if n is not None else 1
    tools = tools_from_audit(db, task_id) if task_id is not None else []
    res = record(
        db,
        person=event.person or event.owner,
        scope=event.scope,
        caller=event.caller,
        owner=event.owner,
        origin="job",
        job_id=event.job_id,
        run_id=run_id,
        task_id=task_id,
        task_kind=f"job:{job['kind']}" if job is not None else "job",
        request=_request_of(db, "job", None, job),
        error_text=_clip(error, ERROR_CAP),
        duration_s=dur,
        tools_tried=tools,
        attempt=attempt,
    )
    return res.data.get("failure_id") if res.ok else None


def _handlers() -> list[Handler]:
    out: list[Handler] = []
    for mod_name, fn_name in HANDLERS:
        try:
            fn = getattr(importlib.import_module(mod_name), fn_name, None)
        except ImportError:
            fn = None
        if callable(fn):
            out.append(fn)
    return out + list(_RUNTIME)


def fire(ctx, event: FailureEvent) -> int:
    """Call every failure handler with (ctx, event). The record writer runs first; the others get
    the event with `failure_id` set. `ctx`: the Coordinator for task failures, the Database for job
    runs. Never raises. Returns the number of handlers called."""
    n = 0
    for fn in _handlers():
        try:
            out = fn(ctx, event)
            n += 1
        except Exception:  # noqa: BLE001 - a package bug must never break the failure path
            log.exception("failure handler %s failed", getattr(fn, "__qualname__", fn))
            continue
        if fn is record_from_event and isinstance(out, int) and event.failure_id is None:
            event = dataclasses.replace(event, failure_id=out)
    return n


def _scope_person(c, chat_id=None) -> tuple[str, str, str | None]:
    """The scope, owner and person of a task: the person whose private chat it is, else the
    engine's personal default. Resolved once here (profile.person_of_scope)."""
    from agent_harbor import profile
    from agent_harbor.engine.act import DEFAULT_SCOPE, OWNER

    conn = _conn(c)
    scope = DEFAULT_SCOPE
    if chat_id is not None:
        try:
            r = conn.execute(
                "SELECT person FROM profile_person WHERE telegram_user_id=?", (int(chat_id),)
            ).fetchone()
        except (sqlite3.Error, TypeError, ValueError):
            r = None
        if r is not None:
            scope = f"personal:{r[0]}"
    person = profile.person_of_scope(conn, scope)
    return scope, (person or OWNER), person


def _engine_scope(c, task_id):
    """An engine step's own (caller, scope, owner) from engine_task, or None."""
    if task_id is None:
        return None
    try:
        return _row(c, "SELECT caller, scope, owner FROM engine_task WHERE task_id=?", (int(task_id),))
    except sqlite3.Error:
        return None


def _origin(c, info: dict) -> str:
    kind = info.get("kind")
    if kind == "chat":
        t = (
            _row(c, "SELECT * FROM task WHERE task_id=?", (info.get("task_id"),))
            if info.get("task_id")
            else None
        )
        if t is not None:
            if t["required_capability"] and str(t["required_capability"]).startswith("engine"):
                return "engine"
            from agent_harbor.awareness.brief import session_kind

            sk = session_kind(t)
            if sk in ("chat", "act", "run"):
                return sk
            if t["capability_class"]:
                return "engine"
        return "chat"
    return kind if kind in ORIGINS else "other"


def coordinator_failed(
    co,
    agent_id: str,
    info: dict,
    error: str | None,
    report: dict | None,
    *,
    origin: str | None = None,
    record_only: bool = False,
) -> int:
    """The coordinator's failure path (coordinator/service.py on_complete, not ok): one call.
    Never raises, never changes the reply that follows. Returns the number of handlers run.
    record_only (round 2, 0118 d): only the run_failure row, no replan or repair handlers (an
    awareness preview step, an Ask that expired unanswered), so such a failure is never silent
    and never starts more work."""
    try:
        from agent_harbor.engine.act import DEFAULT_CALLER

        db = co.db
        conv = db.conversation(info["conversation_id"]) if info.get("conversation_id") is not None else None
        scope, owner, person = _scope_person(db, conv["chat_id"] if conv is not None else None)
        try:
            caller = co.engine_desk.caller_name(agent_id)
        except Exception:  # noqa: BLE001 - a coordinator without the desk (tests)
            caller = DEFAULT_CALLER
        eng = _engine_scope(db, info.get("task_id"))
        if eng is not None:
            from agent_harbor import profile

            caller, scope, owner = eng["caller"], eng["scope"], eng["owner"]
            person = profile.person_of_scope(_conn(db), scope) or owner
        ev = FailureEvent(
            origin=origin if origin in ORIGINS else _origin(db, info),
            person=person,
            scope=scope,
            caller=caller,
            owner=owner,
            agent_id=agent_id,
            task_id=info.get("task_id"),
            execution_id=info.get("execution_id"),
            conversation_id=info.get("conversation_id"),
            task_kind=info.get("kind"),
            error=(error or "")[:ERROR_CAP] or None,
            report=report if isinstance(report, dict) else {},
        )
        if record_only:
            return 1 if record_from_event(co, ev) is not None else 0
        return fire(co, ev)
    except Exception:  # noqa: BLE001
        log.exception("coordinator failure hook failed")
        return 0


def job_run_failed(db, run_id: int, job_id: int, error: str | None, status: str | None = None) -> int:
    """EngineStore.finish_run after a failed run (status: the job's new status, e.g. 'failing').
    Never raises."""
    try:
        row = db.one("SELECT caller, scope, owner FROM job WHERE job_id=?", (job_id,))
        if row is None:
            return 0
        from agent_harbor import profile

        ev = FailureEvent(
            origin="job",
            person=profile.person_of_scope(db.conn, row["scope"]),
            scope=row["scope"],
            caller=row["caller"],
            owner=row["owner"],
            job_id=int(job_id),
            run_id=int(run_id),
            error=(error or "")[:ERROR_CAP] or None,
            job_status=status,
        )
        return fire(db, ev)
    except Exception:  # noqa: BLE001
        log.exception("job failure hook failed")
        return 0


# ---- plain words (chat lines, /failures, /failure <n>, CLI) ----------------------------------------

CAUSE_WORDS = {
    "turn_limit": "ran out of steps",
    "transient": "a temporary problem (usage limit, network or timeout)",
    "needs_setup": "something is not set up yet",
    "permission": "not allowed by your settings or an approval",
    "bad_input": "the request was unclear",
    "budget": "the spending limit was reached",
    "bug": "a bug in Agent Harbor",
    "missing_capability": "a tool I do not have yet",
    "unknown": "an error I could not place",
    "login_expired": "Claude is logged out on this machine",
}
STATUS_WORDS = {
    "open": "open",
    "retrying": "retrying",
    "diagnosing": "checking why",
    "parked": "waiting for setup",
    "rerun": "run again",
    "resolved": "solved",
    "gave_up": "gave up",
    "dropped": "dropped",
}
CB_PREFIX = "fl:"  # fl:<s|r|d>:<failure id>:<hash10>  (Show details, Retry, Drop)


def backfill(db, task_id: int) -> Result:
    """`agent-harbor failures backfill <task>` (task 0121): one run_failure record for a task that
    failed before F1 existed (`failures replan` says "no failure record"). Built the way F1 builds
    it (record_from_event) from the task row, its
    last execution and its last error; no worker report exists, so tools come from audit_event only.

    Plain code: no model, nothing posted, no replan (the record stays `open`, which no tick acts
    on; `failures replan <task>` is the next, separate step). Idempotent: a task that already has
    a record (as task or as the original of a rerun) returns that one. Owner scope only: the task
    must resolve to the owner's personal scope (engine.act.DEFAULT_SCOPE); anything else is
    refused. Only a task whose status is `failed`."""
    from agent_harbor.engine.act import DEFAULT_CALLER, DEFAULT_SCOPE

    t = _row(db, "SELECT * FROM task WHERE task_id=?", (int(task_id),))
    if t is None:
        return Result(False, f"no task {task_id}")
    if t["status"] != "failed":
        return Result(False, f"task {task_id} is {t['status']}, not failed; nothing written")
    prev = _row(
        db,
        "SELECT * FROM run_failure WHERE task_id=? OR original_task_id=? ORDER BY failure_id DESC LIMIT 1",
        (int(task_id), int(task_id)),
    )
    if prev is not None:
        return Result(
            True,
            f"failure {prev['failure_id']} already recorded for task {task_id}; nothing written",
            {"failure_id": int(prev["failure_id"]), "existing": True},
        )
    conv = _row(db, "SELECT * FROM conversation WHERE conversation_id=?", (t["conversation_id"],))
    scope, owner, person = _scope_person(db, conv["chat_id"] if conv is not None else None)
    ex = _row(
        db, "SELECT * FROM execution WHERE task_id=? ORDER BY execution_id DESC LIMIT 1", (int(task_id),)
    )
    agent_id = _get(ex, "agent_id")
    caller = DEFAULT_CALLER
    if agent_id:
        from agent_harbor import agents as registry

        prof = registry.profile(agent_id)
        name = (prof.base_name if prof is not None else agent_id).lower()
        caller = name if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name) else DEFAULT_CALLER
    eng = _engine_scope(db, task_id)
    if eng is not None:
        from agent_harbor import profile

        caller, scope, owner = eng["caller"], eng["scope"], eng["owner"]
        person = profile.person_of_scope(_conn(db), scope) or owner
    if scope != DEFAULT_SCOPE:
        return Result(False, f"task {task_id} is in scope {scope}, not the owner's {DEFAULT_SCOPE}; refused")
    error = _get(ex, "error") or _get(t, "error")
    ev = FailureEvent(
        origin=_origin(db, {"kind": t["kind"], "task_id": int(task_id)}),
        person=person,
        scope=scope,
        caller=caller,
        owner=owner,
        agent_id=agent_id,
        task_id=int(task_id),
        execution_id=_get(ex, "execution_id"),
        conversation_id=t["conversation_id"],
        task_kind=t["kind"],
        error=(str(error) if error else "")[:ERROR_CAP] or "failed (no error text was kept)",
        report={},
    )
    fid = record_from_event(db, ev)
    if fid is None:
        return Result(False, f"task {task_id}: the record could not be written")
    try:
        db.audit(
            "coordinator", "failures.backfill", "ok", entity=f"failure:{fid}", metadata={"task": task_id}
        )
    except Exception:  # noqa: BLE001 - the record is written; the audit line is extra
        log.exception("failures.backfill audit failed")
    rec = get(db, fid)
    return Result(
        True,
        f"failure {fid} recorded for task {task_id} ({rec['cause_class'] if rec is not None else '?'});"
        f" next: agent-harbor failures replan {task_id}",
        {"failure_id": int(fid), "existing": False},
    )


def cause_words(rec) -> str:
    cls = str(_get(rec, "cause_class", "unknown"))
    words = CAUSE_WORDS.get(cls, CAUSE_WORDS["unknown"])
    if cls == "turn_limit" and _get(rec, "turn_limit"):
        used = min(int(_get(rec, "turns_used", 0) or 0), int(_get(rec, "turn_limit")))
        words += f" ({used or _get(rec, 'turn_limit')} of {_get(rec, 'turn_limit')})"
    return words


def record_hash(rec) -> str:
    raw = f"{rec['failure_id']}|{rec['scope']}|{rec['created_at']}"
    return hashlib.sha256(raw.encode()).hexdigest()[:10]


def callback(action: str, rec) -> str:
    return f"{CB_PREFIX}{action}:{int(rec['failure_id'])}:{record_hash(rec)}"


def parse_callback(data: str | None) -> tuple[str, int, str] | None:
    m = re.fullmatch(r"fl:([srd]):(\d{1,12}):([0-9a-f]{10})", str(data or ""))
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def details_markup(rec) -> dict:
    return {"inline_keyboard": [[{"text": "Show details", "callback_data": callback("s", rec)}]]}


def actions_markup(rec) -> dict | None:
    if _get(rec, "status") in ("resolved", "dropped"):
        return None
    row = [{"text": "Drop", "callback_data": callback("d", rec)}]
    if _get(rec, "task_id") is not None:
        row.insert(0, {"text": "Retry", "callback_data": callback("r", rec)})
    return {"inline_keyboard": [row]}


def replan_on() -> bool:
    try:
        from agent_harbor.awareness import switches

        return bool(switches.enabled(SWITCH))
    except Exception:  # noqa: BLE001
        return True


def first_line(rec, *, replan: bool | None = None) -> tuple[str, dict | None, bool]:
    """(text, markup, final) of the chat line right after a failure (item 1.4). While the replan
    path is on and F2 acts on the class: "I ran out of steps on this (8 of 8). Checking why and
    trying another way." Otherwise the final line (what it tried, the cause, [Show details])."""
    replan = replan_on() if replan is None else replan
    cls = str(_get(rec, "cause_class", "unknown"))
    # F2 replans chat, act and run requests; everything else (job, engine, local, dev, review) is told
    working = replan and cls in {c.value for c in REPLANNED} and _get(rec, "origin") in REPLAN_ORIGINS
    if cls == CauseClass.LOGIN_EXPIRED.value:  # task 0127: say what it is and what to do, never a retry
        from agent_harbor.login_outage import login_line

        return login_line(_get(rec, "agent_id")), details_markup(rec), True
    if working:
        if cls == "turn_limit":
            lim = _get(rec, "turn_limit")
            used = min(int(_get(rec, "turns_used", 0) or 0), int(lim)) if lim else None
            n = f" ({used or lim} of {lim})" if lim else ""
            return f"I ran out of steps on this{n}. Checking why and trying another way.", None, False
        if cls == "transient":
            return (
                "This hit a temporary problem (usage limit, network or timeout). I will try again shortly.",
                None,
                False,
            )
        if cls == "needs_setup":
            err = short_error(rec)
            what = f" ({err.rstrip('.')})" if err else ""
            return f"This needs something set up first{what}. Checking what exactly.", None, False
        if cls == "bad_input":
            return "I am not sure what you meant here. Checking how to ask you.", None, False
        if cls == "budget":
            return (
                "This hit the spending limit. I will run it again tomorrow unless you cancel it.",
                None,
                False,
            )
        return "I could not finish this. Checking why and trying another way.", None, False
    return final_text(rec), details_markup(rec), True


SHORT_ERROR_CAP = 200
# classes whose short error text is the useful part of the line (the exact step or the bug)
_SAY_ERROR = frozenset({"needs_setup", "permission", "bug", "unknown"})


def short_error(rec) -> str | None:
    """The error text without the session's own reply ("claude reported an error (x): <reply>"
    keeps only "claude reported an error (x)"), one line, capped. None when empty."""
    text = str(_get(rec, "error_text", "") or "").strip()
    if not text:
        return None
    # the old chat runner put the session's reply after the bracket: cut it. session_error's
    # "<what> failed (<subtype>): <reason>" (task 0127) keeps its cleaned, capped reason.
    if text.startswith("claude reported an error ("):
        end = text.find(")")
        text = text[: end + 1] if end > 0 else text
    return _excerpt(text, SHORT_ERROR_CAP)


def final_text(rec) -> str:
    """The final failure line (item 1.4): what it tried, the cause ([Show details] is the markup)."""
    tried = tools_of(rec)
    tried_text = f"Tried: {tools_text(tried)}." if tried else "No tools were used."
    cause = cause_words(rec)
    err = short_error(rec) if str(_get(rec, "cause_class", "")) in _SAY_ERROR else None
    if err and plain_on() and looks_raw_error(err):
        err = None  # task 0131 (T8): a raw error string never reaches him; [Show details] has it
    if err:
        cause += f": {err}"
    return f"I could not finish this. {tried_text} Cause: {cause}."


# ---- task 0131 (design 3.7, target T8): plain-language errors -------------------------------------
# Switch `chat_prompt_v2` (missing = on). Raw run errors ("claude reported an error
# (error_max_turns)", "claude exited 1 without JSON output", a Python traceback) never go to him as
# agent text: the coordinator's reply paths swap them for a plain line (Coordinator.reply,
# failed_reply, final_text) and log the swap. Only SHORT texts are checked (RAW_SCAN_MAX): a real
# answer that quotes a traceback because he asked about one is longer than that and passes.

RAW_SCAN_MAX = 600
RAW_ERROR_RE = re.compile(
    r"\berror_max_turns\b|\berror_during_execution\b|\berror_max_budget\w*|claude reported an error"
    r"|\bclaude exited -?\d+|\bexited \d+ without JSON\b|\bexit code\b|\bexit status \d+"
    r"|Traceback \(most recent call last\)|\b(session|run) failed \(",
    re.IGNORECASE,
)
_ES_WORDS = frozenset(
    "que de la el los las por para con una uno como pero esta este esto hola gracias ya hecho "
    "listo pagado pagué otra vez reintenta sí cuándo dónde qué cómo mañana hoy oye porfa favor".split()
)
PLAIN = {
    "turn_limit": (
        "I ran out of steps before finishing. Continue where I left off?",
        "Se me acabaron los pasos antes de terminar. ¿Sigo donde me quedé?",
    ),
    "transient": (
        "That hit a temporary problem (a limit, the network or a timeout). I will try again shortly.",
        "Eso chocó con un problema temporal (un límite, la red o el tiempo). Lo intento otra vez en un rato.",
    ),
    "timeout": (
        "That took too long and I stopped it. Want me to try again?",
        "Eso tardó demasiado y lo detuve. ¿Lo intento otra vez?",
    ),
    "tool": (
        "A tool failed while I was on it: {what}. I can try another way.",
        "Una herramienta falló mientras trabajaba: {what}. Puedo intentarlo de otra forma.",
    ),
    "unknown": (
        "I could not finish that. Say \"try again\" and I will take another route.",
        "No pude terminar eso. Dime \"otra vez\" y lo intento por otro camino.",
    ),
}
CONTINUE_LABEL = ("Continue", "Sigue")


def plain_on() -> bool:
    try:
        from agent_harbor.awareness import switches

        return bool(switches.enabled("chat_prompt_v2"))
    except Exception:  # noqa: BLE001 - missing = on
        return True


def looks_raw_error(text: str | None) -> bool:
    t = str(text or "")
    return bool(t.strip()) and len(t) <= RAW_SCAN_MAX and RAW_ERROR_RE.search(t) is not None


def guess_lang(text: str | None) -> str:
    """"es" when his text reads as Spanish (accents, ¿¡ or two common Spanish words), else "en"."""
    t = str(text or "").lower()
    if any(ch in t for ch in "¿¡ñáéíóú"):
        return "es"
    words = re.findall(r"[a-záéíóúñ]+", t)
    return "es" if sum(1 for w in words if w in _ES_WORDS) >= 2 else "en"


def _pick(key: str, lang: str, **fmt) -> str:
    en, es = PLAIN[key]
    return (es if lang == "es" else en).format(**fmt)


def plain_message(rec, lang: str = "en") -> tuple[str, dict | None]:
    """(text, markup) for a failure record in plain words: max turns -> "I ran out of steps before
    finishing. Continue where I left off?" [Continue] (the record's retry); timeout; login expired
    (task 0127's line); a tool error -> what failed in one line; anything else -> the plain
    fallback. Never an error string."""
    cls = str(_get(rec, "cause_class", "unknown") or "unknown")
    if cls == CauseClass.LOGIN_EXPIRED.value:
        from agent_harbor.login_outage import login_line

        return login_line(_get(rec, "agent_id")), None
    if cls == "turn_limit":
        markup = None
        if _get(rec, "task_id") is not None and _get(rec, "failure_id") is not None:
            label = CONTINUE_LABEL[1] if lang == "es" else CONTINUE_LABEL[0]
            markup = {"inline_keyboard": [[{"text": label, "callback_data": callback("r", rec)}]]}
        return _pick("turn_limit", lang), markup
    err = str(_get(rec, "error_text", "") or "")
    if cls == "transient":
        key = "timeout" if re.search(r"timed out|timeout", err, re.IGNORECASE) else "transient"
        return _pick(key, lang), None
    tool = failing_tool(tools_of(rec)) if cls in _TOOL_CLASSES else None
    if tool:
        return _pick("tool", lang, what=str(tool)[:TOOL_NAME_CAP]), None
    return _pick("unknown", lang), None


_TOOL_CLASSES = frozenset({"needs_setup", "permission", "bug"})  # a tool step is what failed


def scrub_reply(text: str | None, lang: str | None = None) -> str | None:
    """The plain line instead of `text` when `text` is a raw run error (switch on); else `text`.
    Logged when it swaps (the raw text stays in the execution and failure records)."""
    if text is None or not plain_on() or not looks_raw_error(text):
        return text
    lang = lang or "en"
    key = "turn_limit" if re.search(r"max_turns|max(imum)? turns", text, re.IGNORECASE) else "unknown"
    log.warning("plain errors: a raw error text was replaced before sending (%s)", key)
    return _pick(key, lang)


def failed_reply(co, info: dict, error: str | None) -> tuple[str, dict | None, str]:
    """(chat text, markup, alert text) for a failed execution, from its record. Without a record
    (the write failed) the old line stays: never silent."""
    rec = for_execution(co.db, info.get("execution_id"))
    if rec is None:
        if plain_on():  # task 0131 (T8): no raw error to him; the alert keeps the reason
            return _pick("unknown", "en"), None, f"failed: {error or 'unknown'}"
        return f"failed: {error or 'unknown error'}", None, f"failed: {error or 'unknown'}"
    text, markup, final = first_line(rec)
    if final and plain_on() and str(_get(rec, "cause_class", "")) == "turn_limit":
        # task 0131 (design 3.7): "I ran out of steps before finishing. Continue where I left off?"
        text, markup = plain_message(rec, guess_lang(_get(rec, "request")))
    if final:
        try:
            update(co.db, rec["failure_id"], told_at=_now(co.db))
        except (sqlite3.Error, ValueError):
            pass
    # the alert names the record; the session's own reply stays out of it (CLI `failures show` has it)
    alert = f"failed ({rec['cause_class']}, failure {rec['failure_id']}): {short_error(rec) or 'unknown'}"
    return text, markup, alert


def post_final(co, failure_id: int) -> bool:
    """F2: the final failure line after the replans (what it tried, the cause, [Show details]),
    direct (not attention-batched) in the topic of the original request. Never raises."""
    try:
        rec = get(co.db, failure_id)
        if rec is None or rec["task_id"] is None:
            return False
        t = co.db.task(int(rec["original_task_id"] or rec["task_id"]))
        conv = co.db.conversation(t["conversation_id"]) if t is not None else None
        if conv is None:
            return False
        from agent_harbor.coordinator.service import says

        co.db.enqueue_outbound(
            conv["chat_id"],
            conv["message_thread_id"] or None,
            says(rec["agent_id"], final_text(rec)),
            conv["conversation_id"],
            int(rec["task_id"]),
            f"agent:{rec['agent_id']}" if rec["agent_id"] else "coordinator",
            reply_markup=details_markup(rec),
        )
        update(co.db, failure_id, told_at=_now(co.db))
        return True
    except Exception:  # noqa: BLE001
        log.exception("final failure line for %s not posted", failure_id)
        return False


def _when(ts) -> str:
    s = str(ts or "")
    return f"{s[5:10]} {s[11:16]}" if len(s) >= 16 else s


def _excerpt(text, cap: int) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= cap else s[: cap - 3].rstrip() + "..."


def list_rows(c, person: str, scope: str, *, limit: int = LIST_DEFAULT, status: str | None = None) -> list:
    sql = "SELECT * FROM run_failure WHERE person=? AND scope=?"
    args: list = [person, scope]
    if status == "open":
        sql += " AND status NOT IN ('resolved','dropped','gave_up')"
    sql += " ORDER BY failure_id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 50)))
    return _rows(c, sql, tuple(args))


def list_line(rec) -> str:
    """One plain line: number, when, kind, the request (excerpt), the cause, the status. Only his
    request text; never the error text or the session's last message."""
    kind = rec["origin"]
    return (
        f'{rec["failure_id"]}. {_when(rec["created_at"])} {kind}: "{_excerpt(rec["request"], 70)}" '
        f"{cause_words(rec)}; {STATUS_WORDS.get(rec['status'], rec['status'])}"
    )


def list_text(c, person: str, scope: str, *, limit: int = LIST_DEFAULT, status: str | None = None) -> str:
    rows = list_rows(c, person, scope, limit=limit, status=status)
    if not rows:
        return "No failed runs recorded."
    head = f"Last {len(rows)} failed run{'s' if len(rows) != 1 else ''} (newest first):"
    return "\n".join([head, *(list_line(r) for r in rows), "/failure <n> for one of them."])


def detail_text(rec, *, full: bool = False) -> str:
    """/failure <n> (full=False: Telegram; no error text, no last message) and the CLI / engine op
    (full=True: adds the raw error and the session's last message, fenced as untrusted data)."""
    from agent_harbor.agents import display_name

    head = f"Failure {rec['failure_id']}"
    bits = [rec["origin"]]
    if rec["task_id"] is not None:
        bits.insert(0, "task %04d" % int(rec["task_id"]))
    if rec["job_id"] is not None:
        bits.append(f"job {rec['job_id']}")
    who = display_name(rec["agent_id"]) if rec["agent_id"] else rec["caller"]
    bits.append(str(who))
    if rec["model"]:
        bits.append(str(rec["model"]))
    lines = [f"{head} ({', '.join(bits)})", f'Asked: "{_excerpt(rec["request"], 300)}"']
    facts = [f"when {_when(rec['created_at'])}"]
    if rec["turns_used"] is not None:
        facts.append(f"{rec['turns_used']} turns" + (f" of {rec['turn_limit']}" if rec["turn_limit"] else ""))
    if rec["cost_usd"] is not None:
        facts.append(f"USD {float(rec['cost_usd']):.2f}")
    if rec["duration_s"] is not None:
        facts.append(f"{int(float(rec['duration_s']))} s")
    lines.append("Run: " + ", ".join(facts))
    lines.append(f"Tried: {tools_text(tools_of(rec), limit=12)}")
    sub = f"; {rec['error_subtype']}" if rec["error_subtype"] else ""
    lines.append(f"Cause: {cause_words(rec)} ({rec['cause_class']}{sub})")
    if short_error(rec):
        lines.append(f"Error: {short_error(rec)}")
    nxt = f"; next: {rec['next_action']}" if rec["next_action"] else ""
    lines.append(f"Status: {STATUS_WORDS.get(rec['status'], rec['status'])}{nxt}; attempt {rec['attempt']}")
    if full:
        from agent_harbor.untrusted import FENCE_BEGIN, FENCE_END, neutralize

        if rec["error_text"]:
            lines += ["Last error:", FENCE_BEGIN, neutralize(rec["error_text"]), FENCE_END]
        if rec["last_message"]:
            lines += ["Last message of the session:", FENCE_BEGIN, neutralize(rec["last_message"]), FENCE_END]
        if rec["diagnosis"]:
            lines += ["Diagnosis:", FENCE_BEGIN, neutralize(rec["diagnosis"]), FENCE_END]
        lines.append(f"Signature: {(rec['error_signature'] or '')[:16]}")
    return "\n".join(lines)


def row_dict(rec, *, full: bool = False) -> dict:
    keep = (
        "failure_id",
        "origin",
        "task_id",
        "job_id",
        "run_id",
        "task_kind",
        "model",
        "turns_used",
        "turn_limit",
        "cost_usd",
        "duration_s",
        "error_subtype",
        "cause_class",
        "status",
        "next_action",
        "attempt",
        "replan_depth",
        "original_task_id",
        "created_at",
    )
    d = {k: rec[k] for k in keep}
    d["request"] = _excerpt(rec["request"], 300)
    d["tools_tried"] = tools_of(rec)
    if full:
        d["error_signature"] = rec["error_signature"]
    return d


def open_lines(c, person: str, scope: str, conversation_id: int | None, limit: int = 3) -> str:
    """Item 1.6: for a chat lease, one line per open failure in the same conversation so the agent
    can explain and troubleshoot (no error text; failure_get has the details)."""
    if conversation_id is None or not person:
        return ""
    try:
        rows = _rows(
            c,
            "SELECT * FROM run_failure WHERE person=? AND scope=? AND conversation_id=?"
            " AND status NOT IN ('resolved','dropped','gave_up') ORDER BY failure_id DESC LIMIT ?",
            (person, scope, int(conversation_id), int(limit)),
        )
    except sqlite3.Error:
        return ""
    if not rows:
        return ""
    out = ["Open failures in this conversation (engine op failure_get <n> for details):"]
    out += [f"- {list_line(r)}" for r in rows]
    return "\n".join(out)


# ---- lease fields (open failures) ------------------------------------------------------------------


def lease_fields(c, task, conversation) -> dict:
    """Extra lease fields of a chat-kind task (repository.lease_next): `limits` {kind} (the session
    kind: worker/chat_prompt.is_chat_turn reads it) and `open_failures` (the brief line). Task 0143b
    removed the turn limit (`limits.max_turns`); the field keeps its name for compatibility.
    Never raises."""
    try:
        if task["kind"] != "chat":
            return {}
        from agent_harbor.awareness.brief import session_kind

        kind = session_kind(task)
        if kind is None:
            return {}
        scope, _owner, person = _scope_person(
            c, conversation["chat_id"] if conversation is not None else None
        )
        out: dict = {"limits": {"kind": kind}}  # task 0143b: no max_turns
        if kind == "chat" and person:
            text = open_lines(c, person, scope, task["conversation_id"])
            if text:
                out["open_failures"] = text
        return out
    except Exception:  # noqa: BLE001 - a lease never fails because of this
        log.exception("failure lease fields")
        return {}


# ---- engine ops ------------------------------------------------------------------------------------


def _args() -> dict:
    from typing import Literal

    from pydantic import BaseModel, ConfigDict, Field

    class _A(BaseModel):
        model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    class ListArgs(_A):
        status: Literal["open", "all"] = Field(default="all", description="open: only unresolved ones.")
        limit: int = Field(default=LIST_DEFAULT, ge=1, le=20)

    class GetArgs(_A):
        id: int = Field(ge=1, description="The failure number (from failure_list or /failures).")

    return {"failure_list": ListArgs, "failure_get": GetArgs}


_ARGS_CACHE: dict | None = None


def __getattr__(name: str):  # ARGS is built lazily (pydantic stays out of the import path)
    global _ARGS_CACHE
    if name == "ARGS":
        if _ARGS_CACHE is None:
            _ARGS_CACHE = _args()
        return _ARGS_CACHE
    raise AttributeError(name)


def _ctx_person(desk, ctx) -> str:
    from agent_harbor import profile

    return profile.person_of_scope(_conn(desk.db), ctx.scope) or ctx.owner


def engine_op(desk, ctx, op: str, args):
    """failure_list / failure_get (reads: -> (text, data)), bound to the caller's scope: an agent
    reads only its scope's records (and its person's)."""
    from agent_harbor.engine.act import Refused

    person = _ctx_person(desk, ctx)
    if op == "failure_list":
        rows = list_rows(desk.db, person, ctx.scope, limit=args.limit, status=args.status)
        return list_text(desk.db, person, ctx.scope, limit=args.limit, status=args.status), {
            "failures": [row_dict(r) for r in rows]
        }
    if op == "failure_get":
        rec = get(desk.db, args.id)
        if rec is None or rec["scope"] != ctx.scope or rec["person"] != person:
            raise Refused(f"no failure {args.id} in {ctx.scope}")
        return detail_text(rec, full=True), {"failure": row_dict(rec, full=True)}
    not_available(op)


def preview_lease_data(c, spec: dict, now) -> dict:
    """`failure_classify --task <id>` (0117 fix d), inside lease_next's transaction: the latest
    failure record of that task in the spec's person and scope, as F2's diagnosis step reads it
    (replan.preview_lease_data). Plain code; nothing is changed."""
    from agent_harbor import replan

    try:
        tid = int((spec.get("args") or {}).get("task"))
    except (TypeError, ValueError):
        return {"skip": "no task id"}
    r = c.execute(
        "SELECT failure_id FROM run_failure WHERE task_id=? AND scope=? AND person=?"
        " ORDER BY failure_id DESC LIMIT 1",
        (tid, spec.get("scope"), spec.get("person")),
    ).fetchone()
    if r is None:
        return {"skip": f"no failure record for task {tid} in this scope"}
    data = replan.preview_lease_data(c, {**spec, "args": {"failure": str(int(r[0]))}}, now)
    data["task_id"] = tid
    return data


def preview_run(cfg, eng: dict, tick=lambda: True) -> dict:
    """`failure_classify --task <id>` (0117 fix d): the failure record plus F2's diagnosis of it,
    nothing acted. The diagnosis is F2's restricted session (no tools, --json-schema, never Haiku,
    the memory gate and the engine budget checked first); deliver=preview, so the result goes
    only to the preview file and the run counts against the engine budget as kind `replan`. The
    record is not touched and no rerun, build, ask or park follows (replan.preview_delivered runs
    only for F2's own owner step)."""
    from agent_harbor import replan

    data = eng.get("data") if isinstance(eng.get("data"), dict) else {}
    rep = replan.preview_run(cfg, eng, tick)
    try:
        body = json.loads(rep.get("text") or "{}")
    except ValueError:
        body = {"error": "unreadable diagnosis"}
    lines = [f"failure_classify (task {data.get('task_id', '?')}): nothing acted"]
    if data.get("failure_id") is not None:
        rec = data.get("record") or {}
        lines.append(
            f"failure {data['failure_id']}: {rec.get('cause_class')} ({rec.get('error_subtype') or '-'}),"
            f" attempt {rec.get('attempt')}, same_error {'yes' if data.get('same_error') else 'no'}"
        )
        lines.append("record: " + json.dumps(rec, ensure_ascii=False, sort_keys=True))
    lines.append("diagnosis: " + json.dumps(body, ensure_ascii=False, sort_keys=True))
    return {**rep, "text": "\n".join(lines)}
