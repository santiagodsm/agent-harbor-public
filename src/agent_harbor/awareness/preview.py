"""Preview: check a feature at night without Telegram (handoff 2026-10-28 section 11; task 0077).

`agent-harbor awareness preview <kind> [args]` only ENQUEUES a one-off engine step (a task with
capability_class PREVIEW_CLASS, the mini worker's engine capability and a JSON spec with
`deliver: "preview"`). The worker LaunchAgent runs it (right TCC context), and the coordinator
writes the result to `<app home>/logs/preview/<kind>-<time>.txt` (0600) instead of Telegram.
Model runs count against the engine budget and record their cost and model.

Registry (packages add their kind here by name, owned by their module):
    register(name, owner, *, role=None, usage_kind=None, options=(), positional=(), help="")
    get(name) -> PreviewKind | None;  names() -> list[str]
    filled(name) -> bool          registered AND name in <owner module>.PREVIEW_KINDS
An unregistered or unfilled kind answers "<kind> preview is not available yet" and enqueues
nothing.

Owner module contract (worker side, called only by worker/preview_runner.py):
    PREVIEW_KINDS: frozenset[str]
    preview_run(cfg, eng, tick) -> dict   {"text": str, "model_run": bool, "model": str|None,
                                           "cost_usd": float|None}; `eng` is the lease: kind,
                                           args, person, scope, model (already checked), budget
                                           (today's counts; no cap since task 0143b), deliver="preview"
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_harbor.awareness._contract import NOT_AVAILABLE

log = logging.getLogger("agent_harbor.awareness.preview")

PREVIEW_CLASS = "awareness_preview"  # task.capability_class of a preview step
DELIVER = "preview"
# task 0083 (A7): a real scheduled step of an owner module rides the same class with deliver
# "telegram": its result goes to the owner's `preview_delivered`, never to a file
DELIVER_OWNER = "telegram"
SPEC_KEY = "awareness_preview"
MAX_TEXT = 200_000
_ARG_RE = re.compile(r"^[A-Za-z0-9_.:@ -]{1,100}$")


@dataclass(frozen=True)
class PreviewKind:
    name: str
    owner: str  # module path, e.g. agent_harbor.awareness.summaries
    role: str | None = None  # models.ROLES key: the lease carries model_for(role)
    usage_kind: str | None = None  # engine_usage kind a model run is recorded under
    options: tuple[tuple[str, tuple[str, ...]], ...] = ()  # (--name, allowed values or () = any)
    positional: tuple[str, ...] = ()  # names of positional args, in order
    help: str = ""


_REGISTRY: dict[str, PreviewKind] = {}


def register(
    name: str,
    owner: str,
    *,
    role: str | None = None,
    usage_kind: str | None = None,
    options: tuple = (),
    positional: tuple[str, ...] = (),
    help: str = "",
) -> PreviewKind:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name):
        raise ValueError(f"bad preview kind name {name!r}")
    k = PreviewKind(name, owner, role, usage_kind, tuple(options), tuple(positional), help)
    _REGISTRY[name] = k
    return k


def get(name: str) -> PreviewKind | None:
    return _REGISTRY.get(name)


def names() -> list[str]:
    return sorted(_REGISTRY)


def owner_module(kind: PreviewKind):
    try:
        return importlib.import_module(kind.owner)
    except ImportError:
        return None


def filled(name: str) -> bool:
    k = get(name)
    if k is None:
        return False
    mod = owner_module(k)
    return mod is not None and name in getattr(mod, "PREVIEW_KINDS", ())


def not_available_text(name: str) -> str:
    return f"{name} preview is {NOT_AVAILABLE}"


_AW = "agent_harbor.awareness."
# The kinds of handoff section 11, all unfilled until their package ships.
register("today", _AW + "summaries", role="morning_brief", usage_kind="brief", help="today summary (A7)")
register("week", _AW + "summaries", role="week_brief", usage_kind="brief", help="week summary (A7)")
register(
    "data_map",
    _AW + "data_map",
    role="data_map",
    usage_kind="data_map",
    help="map of lists and calendars (A2b)",
)
register(
    "calendar_scan",
    _AW + "calendar",
    role="calendar_classify",
    usage_kind="calendar",
    help="calendar understanding (A8)",
)
register("reminders_scan", _AW + "calendar", help="reminders observer (A8)")
register(  # task 0078 (A1): Sonnet candidates, one source per run (handoff section 17)
    "memory_backfill",
    _AW + "memory",
    role="memory_backfill",
    usage_kind="learn",
    options=(("--source", ("calendar", "sent_mail")),),
    help="memory backfill candidates (A1)",
)
register(
    "brief",
    _AW + "brief",
    options=(("--task-kind", ("chat", "act", "run", "triage", "dev")),),
    help="awareness brief for a session kind (A2)",
)
register(
    "tracker_refresh",
    _AW + "trackers",
    role="tracker_classify",
    usage_kind="tracker",
    positional=("id",),
    help="refresh one tracker (A9)",
)
register(
    "learn",
    _AW + "learn",
    role="learn",
    usage_kind="learn",
    options=(("--conversation", ()),),
    help="learning run on one conversation (A6)",
)
register(  # task 0087 (A6): the nightly consolidation step (owner awareness/consolidate.py)
    "consolidate",
    _AW + "consolidate",
    role="consolidate",
    usage_kind="consolidate",
    help="memory consolidation over the active items (A6)",
)


# ---- task 0099 (N0): the kinds of the 2026-10-29 night (handoff section 11). Each owner module
# lists its kind in PREVIEW_KINDS with a stub preview_run (awareness/_contract.stub_preview: nothing
# run, no model), so `preview <kind>` already enqueues deliver=preview end to end; the package
# replaces preview_run. Never Telegram.
_AH = "agent_harbor."
register(
    "failure_classify",
    _AH + "failures",
    role="replan_diagnose",
    usage_kind="replan",
    options=(("--task", ()),),
    help="failure record plus diagnosis, nothing acted (F1)",
)
register(  # F2 0101: the replan diagnosis step (owner step deliver "telegram"; preview writes a file)
    "replan_diagnose",
    _AH + "replan",
    role="replan_diagnose",
    usage_kind="replan",
    options=(("--failure", ()),),
    help="diagnosis of one failure record, nothing acted (F2)",
)
register(
    "job_repair",
    _AH + "job_repair",
    role="job_repair",
    usage_kind="job_repair",
    options=(("--job", ()),),
    help="job repair proposal only (F3)",
)
register(
    "mail_auth",
    _AH + "mail_actions",
    options=(("--message-id", ()),),
    help="mail verdict and reasons, no action (X1)",
)
register("messages_schema", _AH + "messages_watch", help="chat.db PRAGMA table_info only, no rows (M1)")
register("messages_scan", _AH + "messages_watch", help="text scan counts only, cursor untouched (M1)")
register("browser_probe", _AH + "browser.api", help="launch, 3 public sites, RSS, port check, close (B1)")
register(
    "school",
    _AH + "school",
    role="school_brief",
    usage_kind="school",
    options=(("--child", ()),),
    help="school discovery and brief draft, nothing posted (S1)",
)
register(
    "travel_scan",
    _AH + "travel",
    role="travel_extract",
    usage_kind="travel",
    help="trips and reservations from mail, nothing written (S2)",
)
register(
    "subscriptions_scan",
    _AH + "subscriptions",
    role="subscription_extract",
    usage_kind="subscriptions",
    help="subscription candidates from receipts, nothing written (S3)",
)
register("actions", _AH + "action_tracker", help="the action tracker's open items (S4)")
register("weather", _AH + "weather", options=(("--place", ()),), help="fetch and cache, no signal (W1)")
register(  # task 0140 (WP9): Family Folder watch / classify / catch-up / write steps (own cost log)
    "family_folder",
    _AH + "family_folder",
    role="school_brief",
    help="one Family Folder check (listing and cost), nothing written (WP9)",
)
register(  # task 0127: the login probe while Claude is logged out on the mini (one tiny Sonnet answer)
    "login_check",
    _AH + "login_outage",
    role="replan_diagnose",
    usage_kind="replan",
    help="is Claude logged in on the mini? (0127)",
)


def parse_args(kind: PreviewKind, argv: list[str]) -> dict:
    """CLI words -> the spec's args. ValueError with a plain reason."""
    out: dict = {}
    pos = list(kind.positional)
    opts = dict(kind.options)
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            if a not in opts:
                raise ValueError(f"{kind.name}: unknown option {a}")
            if i + 1 >= len(argv):
                raise ValueError(f"{kind.name}: {a} needs a value")
            v = argv[i + 1]
            if opts[a] and v not in opts[a]:
                raise ValueError(f"{kind.name}: {a} must be one of {', '.join(opts[a])}")
            out[a[2:].replace("-", "_")] = v
            i += 2
            continue
        if not pos:
            raise ValueError(f"{kind.name}: unexpected argument {a!r}")
        out[pos.pop(0)] = a
        i += 1
    if pos:
        raise ValueError(f"{kind.name}: missing {', '.join(pos)}")
    for v in out.values():
        if not _ARG_RE.fullmatch(v):
            raise ValueError(f"{kind.name}: argument {v!r} has characters that are not allowed")
    return out


# ---- coordinator side: enqueue, lease, completion -----------------------------------------------


def enqueue(db, cfg, kind_name: str, args: dict, *, person: str, scope: str, caller: str) -> int:
    """Create the one-off preview step. Returns the task id. Raises LookupError when the kind is
    unregistered or unfilled (the CLI prints "not available yet")."""
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI

    if not filled(kind_name):
        raise LookupError(not_available_text(kind_name))
    if not person or not scope or not caller:
        raise ValueError("person, scope and caller are required")
    spec = {
        SPEC_KEY: kind_name,
        "args": args,
        "deliver": DELIVER,
        "person": person,
        "scope": scope,
        "caller": caller,
    }
    chat = int(cfg.authorized_user_id)
    conv = int(db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])
    tid = db.create_task(
        conv, json.dumps(spec, sort_keys=True), MINI, kind="chat", capability_class=PREVIEW_CLASS
    )
    with db.tx() as c:
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
    db.audit("cli", "awareness.preview", "queued", entity=f"task:{tid}", metadata={"kind": kind_name})
    return tid


def spec_of(task_row) -> dict | None:
    """The preview spec of a task row, or None (not a preview step, or malformed)."""
    try:
        if task_row["capability_class"] != PREVIEW_CLASS:
            return None
        spec = json.loads(task_row["prompt"] or "{}")
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    if (
        not isinstance(spec, dict)
        or spec.get("deliver") not in (DELIVER, DELIVER_OWNER)
        or get(str(spec.get(SPEC_KEY))) is None
    ):
        return None
    if not all(isinstance(spec.get(k), str) and spec[k] for k in ("person", "scope", "caller")):
        return None
    return spec


def preview_lease(c, task_row, now: datetime | None = None) -> dict | None:
    """The lease's `engine` field for a preview step (inside Database.lease_next's transaction),
    or None (the caller cancels the task)."""
    from agent_harbor.awareness import models as M
    from agent_harbor.engine import budget as B

    spec = spec_of(task_row)
    if spec is None:
        return None
    k = get(spec[SPEC_KEY])
    out = {
        "mode": "preview",
        "kind": k.name,
        "args": spec.get("args") if isinstance(spec.get("args"), dict) else {},
        "deliver": spec["deliver"],
        "person": spec["person"],
        "scope": spec["scope"],
        "caller": spec["caller"],
        "budget": B.model_allowed(c, B.owner_of(spec["scope"]), now or datetime.now(UTC)),
    }
    # task 0083 (A7): an owner module may add the data its worker step needs (gathered by code in
    # this transaction, or carried in the spec): `preview_lease_data(c, spec, now) -> dict`
    mod = owner_module(k)
    extra = getattr(mod, "preview_lease_data", None) if mod is not None else None
    if callable(extra):
        out["data"] = extra(c, spec, now or datetime.now(UTC))
    if k.role is not None:
        out["role"] = k.role
        out["model"] = M.lease_model(c, k.role, spec["person"], spec["scope"])
    return out


def preview_dir(cfg) -> Path:
    return Path(cfg.logs_dir) / "preview"


def write_result(directory: Path, kind: str, text: str, now: datetime) -> Path:
    """Write one preview result (0600, directory 0700). Never overwrites an earlier result."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = now.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    path = directory / f"{kind}-{stamp}.txt"
    n = 1
    while path.exists():
        n += 1
        path = directory / f"{kind}-{stamp}-{n}.txt"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text if text.endswith("\n") else text + "\n")
    return path


SCRUBBED = "(not kept: the step's candidates live only as memory items)"


def scrub_result(db, task_id: int, rep: dict | None = None, **keep) -> None:
    """Review round 1 (finding 9): a step whose result carries memory candidate texts keeps only
    ids, counts, model and cost in task.result and execution.result, so a later forget leaves no
    copy of the words there."""
    rep = rep if isinstance(rep, dict) else {}
    stub = {k: rep.get(k) for k in ("model", "model_run", "cost_usd") if k in rep}
    body = json.dumps({"engine": {**stub, **keep, "text": SCRUBBED}}, sort_keys=True)
    with db.tx() as c:
        c.execute("UPDATE task SET result=? WHERE task_id=?", (body, int(task_id)))
        c.execute("UPDATE execution SET result=? WHERE task_id=?", (body, int(task_id)))


def _scrubs(kind: PreviewKind | None) -> bool:
    """The owner module lists this kind in SCRUB_RESULT_KINDS (its results carry memory texts)."""
    mod = owner_module(kind) if kind is not None else None
    return kind is not None and kind.name in getattr(mod, "SCRUB_RESULT_KINDS", ())


def on_complete(co, info: dict, ok: bool, result: str | None, error: str | None) -> bool:
    """Coordinator.on_complete: True when this was a preview step (then nothing goes to Telegram).
    Writes the result file and records a model run against the engine budget."""
    t = co.db.task(info["task_id"])
    if t is None or t["capability_class"] != PREVIEW_CLASS:
        return False
    spec = spec_of(t)
    kind = get(spec[SPEC_KEY]) if spec else None
    name = kind.name if kind else "unknown"
    try:
        rep = (json.loads(result or "{}") or {}).get("engine") or {}
    except (ValueError, AttributeError):
        rep = {}
    if not isinstance(rep, dict):
        rep = {}
    owner_step = bool(spec and kind and spec.get("deliver") == DELIVER_OWNER)
    text = (
        str(rep.get("text") or "") if ok else f"FAILED: {error or 'unknown error'}\n{rep.get('text') or ''}"
    )
    cost = rep.get("cost_usd") if rep.get("cost_usd") is not None else "-"
    header = (
        f"# preview {name} (task {info['task_id']}, {'ok' if ok else 'failed'})\n"
        f"# person {spec['person'] if spec else '?'}, scope {spec['scope'] if spec else '?'}, "
        f"model {rep.get('model') or '-'}, cost {cost}\n\n"
    )
    path = None
    if owner_step:  # task 0083: the owner delivers (checks the model's lines, sends to Telegram)
        mod = owner_module(kind)
        fn = getattr(mod, "preview_delivered", None) if mod is not None else None
        try:
            if callable(fn):
                fn(co, spec, info, ok, rep)
        except Exception:  # noqa: BLE001 - a delivery bug must not break completion handling
            log.exception("%s step: delivery failed", name)
        if _scrubs(kind):  # finding 9: delivered (stored as memory items): the texts go
            scrub_result(co.db, info["task_id"], rep)
    elif spec and _scrubs(kind) and (spec.get("args") or {}).get("apply") == "1":
        pass  # a real (applied) step, read later by its owner from task.result: no preview file
    else:
        try:
            path = write_result(preview_dir(co.cfg), name, header + text[:MAX_TEXT], co.db.clock())
        except OSError as e:
            log.warning("preview %s: result not written: %s", name, e)
    if spec and kind and kind.usage_kind and rep.get("model_run") is True:
        from agent_harbor.awareness import models as M
        from agent_harbor.engine import budget as B

        role = kind.role or "chat"
        B.record(
            co.db,
            caller=spec["caller"],
            scope=spec["scope"],
            owner=B.owner_of(spec["scope"]),
            kind=kind.usage_kind,
            job_id=None,
            run_id=None,
            task_id=info["task_id"],
            cost=rep.get("cost_usd"),
            model=M.check_lease_model(rep.get("model"), role),
        )
    co.db.audit(
        "coordinator",
        "awareness.preview",
        "ok" if ok else "failed",
        entity=f"task:{info['task_id']}",
        metadata={"kind": name, "file": path.name if path else None},
    )
    return True
