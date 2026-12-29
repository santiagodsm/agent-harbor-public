"""Worker side of Ask-the owner and the risky-actions hook (the design notes).

Per run (one lease = one execution) the worker uses four files in its session root (internal
disk, 0700 dir, 0600 files), keyed by the execution id:

    ask-<eid>.json           written by the ask MCP server when the session asks (HARBOR_ASK_FILE)
    ask-<eid>.json.session   the Claude session id, written by the risky hook on the Ask call
    risky-<eid>.jsonl        risky-actions matches of this run (the hook appends)
    grants-<eid>.json        approved action hashes for this run (from the lease, single use)

`prepare` (from worker/session.py) adds the hook and the env; `ParkWatch` stops a session that keeps
going after it asked (grace period, then the process group is stopped: the worker is never held
waiting for an answer); `collect` (from the daemon, after every run) reads and deletes the files and
returns the `ask` / `risky` fields of the completion report.

Ask is offered only in chat tasks (they resume by conversation session). Dev, review and plan
sessions get no HARBOR_ASK_FILE: the tool answers that it is not available there.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.worker import risky_hook
from agent_harbor.worker.settings import WorkerConfig

log = logging.getLogger("agent_harbor.worker.ask")

PARKED = -3  # runner_claude._run return code: the session asked and was stopped after the grace
GRACE_S = 45.0  # how long a session may keep going after it asked before the worker stops it
ASK_KINDS = ("chat",)


@dataclass(frozen=True)
class RunFiles:
    ask: Path
    session: Path
    risky: Path
    grants: Path


def run_files(cfg: WorkerConfig, task: dict) -> RunFiles | None:
    eid = task.get("execution_id")
    if not isinstance(eid, int):
        return None
    root = cfg.session_root
    return RunFiles(
        ask=root / f"ask-{eid}.json",
        session=root / f"ask-{eid}.json.session",
        risky=root / f"risky-{eid}.jsonl",
        grants=root / f"grants-{eid}.json",
    )


def rules_path() -> Path | None:
    """HARBOR_RISKY_RULES, else the copy packaged with the app (pyproject force-include), else the
    source checkout's config/risky-actions.json."""
    env = os.environ.get("HARBOR_RISKY_RULES", "").strip()
    if env:
        return Path(env)
    pkg = Path(__file__).resolve().parent.parent / "catalog_data" / "config" / "risky-actions.json"
    if pkg.is_file():
        return pkg
    src = Path(__file__).resolve().parents[3] / "config" / "risky-actions.json"
    return src if src.is_file() else None


def _ensure_root(cfg: WorkerConfig) -> None:
    cfg.session_root.mkdir(parents=True, exist_ok=True, mode=0o700)


def prepare(
    cfg: WorkerConfig, task: dict, names: list[str], scope: str, kind: str
) -> tuple[dict, dict, list[str]]:
    """(hook group to add to PreToolUse, env for the claude process, warnings)."""
    warnings: list[str] = []
    files = run_files(cfg, task)
    env: dict[str, str] = {}
    ask_file = ""
    grants = ""
    if files is not None:
        try:
            # nothing is removed here: one execution may start several claude processes (rollover
            # summary, retry without a lost session); `collect` cleans up after the whole run
            _ensure_root(cfg)
            if kind in ASK_KINDS:
                ask_file = str(files.ask)
                env["HARBOR_ASK_FILE"] = ask_file
            g = task.get("ask_grant")
            if isinstance(g, dict) and isinstance(g.get("action_hash"), str):
                files.grants.write_text(json.dumps([g["action_hash"]]))
                os.chmod(files.grants, 0o600)
                grants = str(files.grants)
        except OSError as e:
            warnings.append(f"ask/risky files not prepared: {e}")
            env.pop("HARBOR_ASK_FILE", None)
            ask_file = ""
    rules = rules_path()
    if rules is None:
        warnings.append("risky-actions rules not found; the hook only records Ask session ids")
    cmd = [
        sys.executable,
        "-I",
        str(Path(risky_hook.__file__).resolve()),
        "--rules",
        str(rules or ""),
        "--log",
        str(cfg.audit_log_path),
        "--matches",
        str(files.risky) if files is not None else "",
        "--agents",
        ",".join(names),
        "--scope",
        scope,
        "--task",
        str(task.get("task_id") if task.get("task_id") is not None else ""),
        "--kind",
        kind or "",
        "--ask-file",
        ask_file,
        "--grants",
        grants,
        "--incidents",
        str(Path.home() / "agent-harbor" / "spool" / "incidents"),  # used only if it exists
        "--max-bytes",
        str(int(cfg.audit_max_bytes)),
        "--keep",
        str(int(cfg.audit_keep)),
    ]
    group = {"matcher": "*", "hooks": [{"type": "command", "command": shlex.join(cmd), "timeout": 10}]}
    return group, env, warnings


class ParkWatch:
    """Wraps the daemon's tick: same progress reports, plus `park_due()` for runner_claude._run,
    True once the session has asked and had GRACE_S to end its turn."""

    def __init__(self, cfg: WorkerConfig, task: dict, tick, grace_s: float | None = None):
        self.files = run_files(cfg, task) if task.get("kind", "chat") in ASK_KINDS else None
        self.tick = tick
        self.grace_s = GRACE_S if grace_s is None else grace_s
        self._seen: float | None = None
        for attr in ("on_pid", "checkpoint"):
            if hasattr(tick, attr):
                setattr(self, attr, getattr(tick, attr))

    def __call__(self):
        return self.tick()

    def park_due(self) -> bool:
        if self.files is None or not self.files.ask.exists():
            return False
        if self._seen is None:
            self._seen = time.monotonic()
            log.info("session asked Owner; it has %.0fs to end its turn", self.grace_s)
        return time.monotonic() - self._seen >= self.grace_s


def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _s(v, n: int) -> str:
    return (v if isinstance(v, str) else "" if v is None else str(v))[:n]


def sanitize(ask: dict) -> dict:
    """Clip the model-written ask to the API's limits, so a malformed question can never make the
    completion itself fail validation (the coordinator re-checks and refuses what is wrong)."""
    opts = ask.get("options")
    action = ask.get("action")
    out = {
        "question": _s(ask.get("question"), 1000),
        "options": [_s(o, 60) for o in opts[:10]] if isinstance(opts, list) else [],
        "allow_free_text": ask.get("allow_free_text") is not False,
        "kind": _s(ask.get("kind") or "question", 20),
        "why": _s(ask.get("why"), 500) or None,
        "session_id": _s(ask.get("session_id"), 100) or None,
        "caller": _s(ask.get("caller"), 60),
        "scope": _s(ask.get("scope"), 100),
    }
    mail = ask.get("mail")
    if isinstance(mail, dict):  # task 0065: an email to approve; the coordinator re-checks it
        def addrs(v):
            if isinstance(v, str):
                v = [v]
            return [_s(a, 300) for a in v[:25]] if isinstance(v, list) else []

        out["mail"] = {
            "to": addrs(mail.get("to")),
            "cc": addrs(mail.get("cc")),
            "bcc": addrs(mail.get("bcc")),
            "subject": _s(mail.get("subject"), 1000),
            "body": _s(mail.get("body"), 10_000),
            "from": _s(mail.get("from"), 300),
        }
        if mail.get("format") is not None:  # task 0073: "html" (formatted) or "text"
            out["mail"]["format"] = _s(mail.get("format"), 20)
    contact = ask.get("contact")
    if isinstance(contact, dict):  # task 0067: a contact change to approve; the coordinator re-checks it
        try:
            fits = len(json.dumps(contact, ensure_ascii=False)) <= 20_000
        except (TypeError, ValueError):
            fits = False
        out["contact"] = contact if fits else {"op": "too_large"}
    tk = ask.get("takeover")
    if isinstance(tk, dict):  # task 0110 (B2): written by browser_takeover; the coordinator re-checks it
        out["takeover"] = {"site": _s(tk.get("site"), 253), "reason": _s(tk.get("reason"), 20)}
    message = ask.get("message")
    if isinstance(message, dict):  # task 0109: a text to approve; the coordinator re-checks it
        keep = ("to", "chat", "service", "body", "name", "match", "participants")
        out["message"] = {k: message[k] for k in keep if k in message}
        if isinstance(out["message"].get("body"), str):
            out["message"]["body"] = out["message"]["body"][:4000]
        if isinstance(out["message"].get("participants"), list):
            out["message"]["participants"] = [_s(x, 254) for x in out["message"]["participants"][:20]]
    items = ask.get("tracker_items")
    if isinstance(items, list):  # review r2: tracked actions this approval moves; the coordinator checks
        out["tracker_items"] = [
            int(i) for i in items[:10] if isinstance(i, int) and not isinstance(i, bool) and 0 < i < 10**12
        ]
    if isinstance(action, dict):
        out["action"] = {
            "tool": _s(action.get("tool"), 100),
            "text": _s(action.get("text"), 2000),
            "summary": _s(action.get("summary"), 300),
        }
    return out


def collect(cfg: WorkerConfig, task: dict, res, names: list[str], scope: str) -> dict:
    """The completion fields of this run: {"ask": {...}} and/or {"risky": [...]}. Always removes
    the run's files (also when nothing is reported, e.g. a lost lease)."""
    files = run_files(cfg, task)
    out: dict = {}
    if files is None:
        return out
    try:
        ask = _read_json(files.ask) if files.ask.exists() else None
        if isinstance(ask, dict) and task.get("kind", "chat") in ASK_KINDS:
            # the session that called the tool (recorded by the hook), else the run's JSON result
            try:
                sid = files.session.read_text(encoding="utf-8").strip()[:100] or None
            except OSError:
                sid = None
            sid = sid or getattr(res, "session_id", None)
            # who asks and whose data: from the worker's own config, never from the model
            ask["caller"] = names[0] if names else ""
            ask["scope"] = scope
            ask["session_id"] = sid
            out["ask"] = sanitize(ask)
        if files.risky.exists():
            recs = []
            for line in files.risky.read_text(encoding="utf-8", errors="replace").splitlines()[:200]:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                recs.append(
                    {
                        "rule": str(r.get("rule") or "?")[:60],
                        "title": str(r.get("title") or "")[:200],
                        "mode": str(r.get("mode") or "log")[:10],
                        "decision": str(r.get("decision") or "logged")[:30],
                        "tool": str(r.get("tool") or "")[:100],
                        "excerpt": str(r.get("excerpt") or "")[:400],
                    }
                )
            if recs:
                out["risky"] = recs[:50]
    finally:
        for p in (files.ask, files.session, files.risky, files.grants, Path(str(files.grants) + ".used")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    return out
