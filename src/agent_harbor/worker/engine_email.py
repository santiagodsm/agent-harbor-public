"""Worker side of the email path: one engine task = probe, triage, executor (the design notes
2, 5; the design notes). Runs on the mini worker only.

It lives in worker/, not engine/: the engine package never starts a process (CLAUDE.md Rule 1,
checked by tests/test_engine_core.py). The pure parts are engine/probe_mail.py, engine/triage.py
(flags, prompt, schema, output check) and engine/executor.py (allowlist, ledger); the claude
process for triage and the harbor-mac calls are started here.

The task is a chat-kind task with required_capability ENGINE_CAPABILITY; the lease carries
`engine` (built by the coordinator, engine/email_path.py: never from model text) with the mode:

- watch:  probe Mail's store -> deterministic filters -> triage (restricted session, JSON only)
          -> executor.decide (allowlist) -> executor.perform (configured lists / calendars / drafts).
- send:   one approved mail.send through `harbor-mac mail send --approval <id>`.
- answer / closed: nothing to do on the worker (the coordinator records the answer or the
          rejection when this completes).

The report goes back as JSON in the completion's `result` ({"engine": {...}}). It never contains
an email body (decision 13): only headers, Shelly's summaries and her proposals.

The worker advertises the capability only when the setup session wrote the mail allowlist with
`"enabled": true` (`~/agent-harbor/config/mail-allowlist.json`), so before that no engine task can
be leased by anyone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agent_harbor.awareness import access
from agent_harbor.awareness.models import check_lease_model  # task 0077
from agent_harbor.claude_result import session_error
from agent_harbor.connectors import mail_store as MS
from agent_harbor.connectors._subproc import ConnectorTimeout
from agent_harbor.engine import executor as X
from agent_harbor.engine import probe_mail as P
from agent_harbor.engine import triage as T
from agent_harbor.engine import triage_brief
from agent_harbor.engine.email_path import ENGINE_CAPABILITY  # re-exported for worker/daemon.py
from agent_harbor.worker.runner_claude import RunResult, _kill_group, _parse_output

__all__ = ["ENGINE_CAPABILITY", "EngineSettings", "HarborMac", "capable", "run_engine_task", "run_triage"]

log = logging.getLogger("agent_harbor.engine.email_worker")

TRIAGE_CACHE_S = 24 * 3600
BASELINE_REPORT_MAX = 1000  # message ids reported from a baseline run (~60 KB)
APP = Path.home() / "agent-harbor"


@dataclass
class EngineSettings:
    state_dir: Path = APP / "run" / "engine"
    helper: Path = APP / "libexec" / "harbor-mac"
    allowlist: Path = APP / "config" / P.ALLOWLIST_FILE
    connectors: Path = APP / "config" / X.CONNECTORS_FILE  # W20: calendar/reminders write switch
    mail_root: Path = MS.DEFAULT_MAIL_ROOT
    triage_model: str = T.DEFAULT_MODEL
    triage_timeout_s: int = T.DEFAULT_TIMEOUT_S
    memory_gate: bool = True  # PA 2.4: memory pressure normal and swap under 2 GB
    home: Path = APP  # W21: app home of harbor-files' spool and <home>/tmp staging
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, env=None) -> EngineSettings:
        env = os.environ if env is None else env
        kw: dict = {}
        for name, key, conv in (
            ("HARBOR_ENGINE_STATE_DIR", "state_dir", Path),
            ("HARBOR_MAC_BIN", "helper", Path),
            ("HARBOR_MAIL_ALLOWLIST", "allowlist", Path),
            ("HARBOR_ENGINE_CONNECTORS", "connectors", Path),
            ("HARBOR_MAIL_ROOT", "mail_root", Path),
            ("HARBOR_ENGINE_TRIAGE_MODEL", "triage_model", str),
            ("HARBOR_ENGINE_TRIAGE_TIMEOUT_S", "triage_timeout_s", int),
            ("HARBOR_HOME", "home", Path),
        ):
            if env.get(name):
                kw[key] = conv(env[name])
        if env.get("HARBOR_ENGINE_MEMORY_GATE") == "0":
            kw["memory_gate"] = False
        return cls(**kw)


def capable(settings: EngineSettings | None = None) -> bool:
    """Advertised as ENGINE_CAPABILITY: the setup session enabled the mail allowlist."""
    s = settings or EngineSettings.from_env()
    enabled, _ = P.read_allowlist(s.allowlist)
    return enabled


def _result(ok: bool, report: dict, error: str | None = None, cost=None, turns=None, ms=None):
    return RunResult(
        ok,
        json.dumps({"engine": report}, ensure_ascii=False, sort_keys=True),
        error,
        None,
        cost,
        turns,
        ms,
        None,
    )


def run_engine_task(
    cfg, task: dict, agent_label: str, tick=lambda: True, settings: EngineSettings | None = None
):
    """Entry point from worker/daemon.py. Never raises: every failure is a reported outcome."""
    s = settings or EngineSettings.from_env()
    eng = task.get("engine")
    if not isinstance(eng, dict) or eng.get("mode") not in (
        "watch", "send", "answer", "closed", "undo", "style", "preview", "data_map", "calendar",
        "tracker",  # task 0088 (A9)
        "messages",  # task 0106 (M1): text messages probe (chat.db, read-only, worker only)
    ):
        # an engine-capability task without its lease data is never run as a chat
        return _result(False, {"mode": None}, "engine task without engine lease data; refused")
    mode = eng["mode"]
    try:
        if mode == "watch":
            return _watch(cfg, eng, s, tick)
        if mode == "send":
            return _send(eng, s)
        if mode == "undo":
            return _undo(eng, s)
        if mode == "style":  # task 0070: profile learning from Sent mail and corrections
            from agent_harbor.worker.engine_profile import run_style

            return run_style(cfg, eng, s, tick)
        if mode == "data_map":  # task 0082 (A2b): map of lists and calendars, read-only
            from agent_harbor.worker.engine_data_map import run_data_map

            return run_data_map(cfg, eng, s, tick)
        if mode == "calendar":  # task 0084 (A8): calendar watch, reminders observer, classification
            from agent_harbor.worker.engine_calendar import run_calendar

            return run_calendar(cfg, eng, s, tick)
        if mode == "tracker":  # task 0088 (A9): a tracker refresh (calendar source; A10 adds more)
            from agent_harbor.worker.engine_tracker import run_tracker

            return run_tracker(cfg, eng, s, tick)
        if mode == "messages":  # task 0106 (M1)
            from agent_harbor.worker.engine_messages import run_messages

            return run_messages(cfg, eng, s, tick)
        if mode == "preview":  # task 0077: `agent-harbor awareness preview`, result to a file
            from agent_harbor.worker import engine_data_map  # noqa: F401 - task 0082: data_map preview
            from agent_harbor.worker.preview_runner import run_preview

            rep = run_preview(cfg, eng, tick)
            return _result(True, rep, cost=rep.get("cost_usd"))
        return _result(True, {"mode": mode, "action_id": eng.get("action_id")})
    except Exception as e:  # noqa: BLE001 - a bug must become a failed run, not a dead worker
        log.exception("engine task %s failed", task.get("task_id"))
        return _result(
            False,
            {"mode": mode, "job_id": eng.get("job_id"), "run_id": eng.get("run_id")},
            f"{type(e).__name__}: {e}"[:500],
        )


# ---- send ------------------------------------------------------------------------------------------


def _send(eng: dict, s: EngineSettings):
    ex = X.Executor(HarborMac(s.helper), X.Ledger(s.state_dir / "ledger"))
    eff = ex.send(str(eng["key"]), str(eng["approval_id"]), eng.get("message") or {})
    rep = {"mode": "send", "action_id": eng.get("action_id"), "effect": eff.as_dict()}
    if eff.connector:
        rep["connectors"] = {eff.connector: {"state": "failing", "reason": eff.error or "not_authorized"}}
    return _result(
        eff.state in ("done",), rep, None if eff.state == "done" else f"send {eff.state}: {eff.error}"
    )


def _undo(eng: dict, s: EngineSettings):
    """[Undo] of a family write (review fix): remove Shelly's own event / complete her reminder.
    harbor-mac only touches items in the targets that carry this action's harbor URL."""
    helper = HarborMac(s.helper)
    if isinstance(eng.get("unmerge"), int):  # task 0141: [Undo] of an automatic merge
        from agent_harbor.worker import merge_confirm as MC

        ok, rep = MC.unmerge(eng, helper, lambda what: access.current().write(what))
        return _result(ok, rep, None if ok else "undo: some copies were not restored")
    if eng.get("confirm"):  # task 0141: automatic merge, confirmed by Sonnet on the live copies
        from agent_harbor.worker import merge_confirm as MC

        ok, rep, err, _cost = MC.merge(
            eng, helper, lambda what: access.current().write(what), journal_dir=s.state_dir / "merge-journal"
        )
        return _result(ok, rep, err)  # the API cost is a real ledger row (calendar_dedup.record_auto)
    if isinstance(eng.get("drops"), list):  # task 0132 (WP3): [Merge] of duplicates
        return _merge(eng, helper)
    typ = str(eng.get("type") or "")
    url = X.action_url(str(eng.get("key") or ""))
    ext = eng.get("external_id") if isinstance(eng.get("external_id"), str) else None
    # review round 2 (finding 5): an undo is a write too, refused like list routing's undo when
    # `access.calendar.write` / `access.reminders.write` is false (daemon `access.use`; a snapshot
    # whose hash does not match runs restricted, so this refuses too)
    what = {"calendar_event": "calendar", "reminder": "reminders"}.get(typ)
    if what is not None and not access.current().write(what):
        why = f"{what} writes are off (setting access.{what}.write); nothing was undone"
        rep = {"mode": "undo", "action_id": eng.get("action_id"), "effect": {"state": "failed", "error": why}}
        return _result(False, rep, why)
    if typ == "calendar_event":
        params = {"url": url, **({"id": ext} if ext else {})}
        res = helper.call("cal", "delete", params)
    elif typ == "reminder" and ext:
        res = helper.call("rem", "complete", {"id": ext})
    else:
        eff0 = {"state": "failed", "error": "nothing to undo"}
        rep = {"mode": "undo", "action_id": eng.get("action_id"), "effect": eff0}
        return _result(False, rep, "undo: nothing to undo")
    conn = X.CONNECTOR.get(typ)
    eff: dict = {"state": "done" if res.ok else "failed", "code": res.code}
    if not res.ok:
        eff["error"] = str(res.data.get("error") or f"exit {res.code}")[:200]
        if res.code in (3, 6) and conn:
            eff["connector"] = conn
    rep = {"mode": "undo", "action_id": eng.get("action_id"), "effect": eff}
    return _result(res.ok, rep, None if res.ok else f"undo failed: {eff.get('error')}")


def _merge(eng: dict, helper):
    """Task 0132 (WP3 3.6b): remove the extra copies of one duplicate set. Each goes by its own
    harbor URL (+ id), so harbor-mac refuses anything Harbor did not create; the kept copy is not in
    the list. Reminders are completed, never deleted (as [Undo] does)."""
    import re

    results = []
    for d in eng["drops"][:20]:
        typ, key = str(d.get("type") or ""), str(d.get("key") or "")
        what = {"calendar_event": "calendar", "reminder": "reminders"}.get(typ)
        if what is None or not re.fullmatch(r"[0-9a-f]{64}", key):
            results.append({"ref": d.get("ref"), "state": "failed", "error": "bad member"})
            continue
        if not access.current().write(what):
            results.append({"ref": d.get("ref"), "state": "failed", "error": f"{what} writes are off"})
            continue
        ext = d.get("external_id") if isinstance(d.get("external_id"), str) else None
        if typ == "calendar_event":
            res = helper.call("cal", "delete", {"url": X.action_url(key), **({"id": ext} if ext else {})})
            gone = res.ok or (res.code == 6 and res.data.get("error") == "event_not_found")
        else:
            res = helper.call("rem", "complete", {"id": ext or ""})
            gone = res.ok
        results.append(
            {
                "ref": d.get("ref"),
                "state": "removed" if gone else "failed",
                **({} if gone else {"error": str(res.data.get("error") or f"exit {res.code}")[:200]}),
            }
        )
    ok = all(r["state"] == "removed" for r in results) and bool(results)
    rep = {"mode": "undo", "action_id": None, "merge": eng.get("merge"), "results": results}
    return _result(ok, rep, None if ok else "merge: some copies were not removed")


# ---- watch -----------------------------------------------------------------------------------------


def _local_iso(epoch) -> str:
    try:
        return datetime.fromtimestamp(int(epoch)).astimezone().isoformat(timespec="minutes")
    except (TypeError, ValueError, OSError):
        return ""


def _memory_ok(s: EngineSettings) -> tuple[bool, str]:
    if not s.memory_gate:
        return True, "off"
    from agent_harbor.files.resources import ResourceGate

    return ResourceGate(s.state_dir).check()


def _cache_key(items: list[T.TriageItem]) -> str:
    return hashlib.sha256("\n".join(sorted(i.message_id for i in items)).encode()).hexdigest()


def _cache_get(s: EngineSettings, key: str) -> dict | None:
    p = s.state_dir / "triage-cache" / f"{key}.json"
    try:
        if time.time() - p.stat().st_mtime > TRIAGE_CACHE_S:
            return None
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def _cache_put(s: EngineSettings, key: str, data: dict) -> None:
    d = s.state_dir / "triage-cache"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    for old in d.glob("*.json"):  # keep it small: drop entries past their use
        try:
            if time.time() - old.stat().st_mtime > TRIAGE_CACHE_S:
                old.unlink()
        except OSError:
            pass
    tmp = d / f"{key}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(d / f"{key}.json")


def _drain_mail_actions(eng: dict, s: EngineSettings) -> dict | None:
    """The queued mail actions of the lease (X1 mail_actions.run_queued): switch `mail_actions`
    honoured on both sides, at most DRAIN_MAX items within DRAIN_BUDGET_S, each helper call with
    its own timeout. A helper that is too old or missing stops the drain quietly (needs_setup).
    None when nothing was queued. Never raises."""
    q = eng.get("mail_actions")
    if not isinstance(q, dict) or not q.get("queued"):
        return None
    try:
        from agent_harbor import mail_actions as MA
        from agent_harbor.worker.mail_actions_worker import WorkerPorts

        env = {**os.environ, "HARBOR_MAC_BIN": str(s.helper), "HARBOR_MAIL_ROOT": str(s.mail_root)}
        person, scope = str(q.get("person") or ""), str(q.get("scope") or "")
        return MA.run_queued(WorkerPorts(env), person, scope, q["queued"])
    except Exception as e:  # noqa: BLE001 - the mail run goes on without the drain
        log.warning("mail action drain: %s", type(e).__name__)
        left = len(q.get("queued") or [])
        return {"done": [], "needs_setup": False, "left": left, "error": type(e).__name__}


def _watch(cfg, eng: dict, s: EngineSettings, tick):
    rep: dict = {
        "mode": "watch",
        "job_id": eng.get("job_id"),
        "run_id": eng.get("run_id"),
        "cursor": None,  # None: do not move the cursor
        "messages": [],
        "decisions": [],
        "effects": [],
        "connectors": {},
    }
    s.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    drained = _drain_mail_actions(eng, s)  # integration 0117 (fix f): queued junk/block/undo work
    if drained is not None:
        rep["mail_actions"] = drained
    state = P.ProbeState(s.state_dir / f"probe-{int(eng['job_id'])}.json")
    helper = HarborMac(s.helper)
    failing = {k for k, v in (eng.get("connectors") or {}).items() if v == "failing"}
    if "mail_store" in failing:
        rep["retry"] = "mail store connector failing"
        return _result(True, rep)

    def body_fallback(m: MS.MailMessage) -> str | None:
        if "harbor_mac:mail" in failing:
            return None
        # the mailbox the message really is in (a Shelly-labelled mail from a stranger is triaged
        # as INBOX mail but its body is still found under Shelly)
        box = MS.SHELLY if m.shelly_unverified or MS.is_shelly(m) else "INBOX"
        r = helper.call("mail", "body", {"id": str(m.rowid), "account": m.account, "mailbox": box})
        if r.code == 3:
            failing.add("harbor_mac:mail")
            rep["connectors"]["harbor_mac:mail"] = {"state": "failing", "reason": str(r.data.get("error"))}
        return r.data.get("body") if r.ok and isinstance(r.data.get("body"), str) else None

    cur = MS.MailCursor.from_dict(eng.get("cursor"))
    try:
        pr = P.probe(
            eng.get("config") or {},
            cur,
            # ordered (newest first, as the lease lists them) with O(1) lookups: the reader keeps
            # the newest keys when it caps what it hands its child
            dict.fromkeys(str(k) for k in (eng.get("seen") or []) if isinstance(k, str)),
            allowlist_path=s.allowlist,
            state=state,
            body_fallback=body_fallback,
            mail_root=s.mail_root,
        )
    except MS.MailStoreBusy:
        rep["retry"] = "mail store busy"
        return _result(True, rep)
    except ConnectorTimeout as e:
        rep["note"] = "mail store timeout"  # counts as a failed run (3 in a row: failing)
        return _result(False, rep, f"mail store read timed out: {e}"[:300])
    except (
        MS.MailStoreFormatChanged,
        MS.MailStoreUnavailable,
        MS.MailStoreConfigError,
        P.ProbeConfigError,
    ) as e:
        rep["connectors"]["mail_store"] = {"state": "failing", "reason": str(e)[:300]}
        return _result(False, rep, str(e)[:300])
    finally:
        state.save()

    rep.update(baseline=pr.baseline, has_more=pr.has_more, freshness=pr.freshness, held=pr.held)
    triage_list = pr.to_triage()
    keys = {}
    for n, p in enumerate(triage_list, 1):
        keys[p.m.message_id] = f"m{n}"
    if pr.baseline:
        # only ids (newest first, capped): the report must stay small (result <= 200k chars)
        newest = sorted(pr.messages, key=lambda p: p.m.date_received or 0, reverse=True)
        rep["messages"] = [
            {
                "message_id": p.m.message_id,
                "seen_keys": MS.seen_keys(p.m),
                "account": p.m.account,
                "state": "baseline",
            }
            for p in newest[:BASELINE_REPORT_MAX]
        ]
        rep["baseline_count"] = len(pr.messages)
    for p in [] if pr.baseline else pr.messages:
        meta = p.meta()
        if p.m.message_id in keys:
            meta["key"] = keys[p.m.message_id]
        rep["messages"].append(meta)

    if not triage_list:
        rep["cursor"] = pr.cursor.to_dict()
        return _result(True, rep)

    ok, why = _memory_ok(s)
    if not ok:  # PA 2.4: wait and retry; the cursor stays, nothing is marked seen
        rep["messages"], rep["cursor"], rep["retry"] = [], None, f"memory: {why}"
        return _result(True, rep)

    items = [
        T.TriageItem(
            key=keys[p.m.message_id],
            message_id=p.m.message_id,
            mailbox=p.m.mailbox,
            sender_name=p.m.sender_name,
            sender_address=p.m.sender_address,
            subject=p.m.subject,
            date=_local_iso(p.m.date_received),
            attachments=[str(a.get("name") or "")[:120] for a in (p.m.attachments or [])],
            body=p.m.body_text or "",
            body_note="body not available" if p.state == "no_body" else "",
        )
        for p in triage_list
    ]
    ck = _cache_key(items)
    cached = _cache_get(s, ck)
    # task 0077: the lease's model (coordinator policy), else this worker's setting; checked again
    # against the allowlist here before Claude starts (a Haiku name never reaches the CLI)
    triage_model = check_lease_model(eng.get("model") or s.triage_model, "triage_mail")
    # task 0086 (A5): coordinator text only (lease data, never from mail); the triage list of
    # trackers bounds which `tracker` ids survive parse_output
    aw_text = eng.get("awareness") if isinstance(eng.get("awareness"), str) and eng["awareness"] else None
    trackers = [t for t in (eng.get("trackers") or []) if isinstance(t, dict)]
    # task 0116 (L2): the coordinator's notes about this batch's senders join the brief's data
    # block (lease data; matched on sender name, address words and domain; capped in triage_brief)
    aw_prompt, note_ids = triage_brief.with_sender_notes(
        aw_text, eng.get("sender_notes"), [(i.sender_address, i.sender_name) for i in items]
    )
    if cached is not None:
        tri = T.TriageResult(cached["items"], cached["proposals"], 0.0, 0, 0, "cache")
    else:
        from agent_harbor.engine.jobs import local_tz_name

        try:
            tri = run_triage(
                items,
                claude_bin=cfg.claude_bin,
                work_root=s.state_dir / "tmp",
                today=datetime.now().astimezone().date().isoformat(),
                tz=local_tz_name(),
                preferences=[str(x) for x in (eng.get("preferences") or [])],
                profile=str(eng.get("profile") or "") or None,  # task 0070: his writing profile
                # task 0086 (A5): the coordinator's brief and tracker list, before the fence
                awareness=aw_prompt,
                trackers=trackers,
                model=triage_model,
                timeout_s=s.triage_timeout_s,
                tick=tick,
            )
        except T.TriageError as e:
            # nothing marked seen, cursor kept: the same emails are triaged again next run
            rep["messages"], rep["cursor"] = [], None
            return _result(False, rep, f"triage: {e}"[:500])
        _cache_put(s, ck, {"items": tri.items, "proposals": tri.proposals})
    rep["triage"] = {
        "items": tri.items,
        "proposals": tri.proposals,
        "cost_usd": tri.cost_usd,
        "num_turns": tri.num_turns,
        "duration_ms": tri.duration_ms,
        "raw_kind": tri.raw_kind,
        "model": triage_model,  # task 0077: engine_usage.model
    }
    if aw_text and tri.raw_kind in ("structured_output", "result"):
        # task 0086 (A5): the brief really reached a model; the coordinator records its provenance
        # only when its own rebuild has this hash (what the model saw, not what it was sent)
        rep["triage"]["awareness_sha256"] = awareness_sha(aw_text)
        if note_ids:  # task 0116: recorded by the coordinator only if in its own index
            rep["triage"]["sender_note_ids"] = note_ids
    rel = {i.get("item"): i.get("relevance") for i in tri.items if isinstance(i, dict)}
    xitems = [
        X.Item(
            key=keys[p.m.message_id],
            message_id=p.m.message_id,
            account=p.m.account,
            mailbox=p.m.mailbox,
            sender_address=p.m.sender_address,
            sender_name=p.m.sender_name,
            subject=p.m.subject,
            handoff=MS.is_shelly(p.m),
            relevance=rel.get(keys[p.m.message_id]),
        )
        for p in triage_list
    ]
    sw = X.read_connector_switch(s.connectors)  # W20: inert until the permissions session
    pol = X.Policy(
        calendar_writes=bool((eng.get("policy") or {}).get("calendar_writes")) and sw["calendar"],
        reminder_writes=sw["reminders"],
        failing=frozenset(failing),
        writes_today=(eng.get("policy") or {}).get("writes_today") or {},  # informational (0143b)
    )
    decisions = X.decide(tri.proposals, xitems, pol)
    ex = X.Executor(helper, X.Ledger(s.state_dir / "ledger"))
    effects = ex.perform(decisions, eng.get("known") or {})
    for c in ex.failing:
        rep["connectors"][c] = {"state": "failing", "reason": "not_authorized or setup missing"}
    rep["decisions"] = [d.as_dict() for d in decisions]
    rep["effects"] = [e.as_dict() for e in effects]
    # W21: attachments of the emails worth acting on go to the file pipeline (untrusted path)
    rep["attachments"] = hand_in_attachments(eng.get("config") or {}, s, triage_list, tri.items, keys)
    rep["cursor"] = pr.cursor.to_dict()
    return _result(True, rep, cost=tri.cost_usd, turns=tri.num_turns, ms=tri.duration_ms)


# ---- attachments -> file pipeline (W21, PA 8.2 and 7.3 step 3; OPERATIONS 30) --------------------


def _wants_attachments(mode: str, relevance: str | None, mailbox: str) -> bool:
    """Job config `attachments`: "act" (default: emails triage marked act, and every hand-off in
    the Shelly mailbox), "all" (also info), "off"."""
    if mode == "off":
        return False
    if mailbox.casefold() == MS.SHELLY.casefold():
        return True
    if mode == "all":
        return relevance in ("act", "info")
    return relevance == "act"


def hand_in_attachments(
    config: dict, s: EngineSettings, triage_list: list, tri_items: list, keys: dict
) -> list[dict]:
    """Decode the attachments of the chosen emails from their .emlx (child process, read-only, 20 s
    limit) into a private temp dir on the internal disk, then hand each to the pipeline through
    engine.file_intake (caps, real type check, untrusted). The matter does not exist yet (the
    coordinator opens it when it records this run), so the link is `email:<Message-ID>`; the
    matter desk finds the matter through the email link. Never raises: errors are reported."""
    from agent_harbor.engine import file_intake as FI

    mode = str(config.get("attachments") or "act")
    if mode == "off" or not FI.pipeline_ready(s.home):
        return []
    relevance = {i.get("item"): i.get("relevance") for i in tri_items or [] if isinstance(i, dict)}
    out: list[dict] = []
    budget = FI.MAX_RUN_BYTES
    for p in triage_list:
        m = p.m
        if not m.attachments or not m.emlx_path or m.partial or p.state != "new":
            continue
        if not _wants_attachments(mode, relevance.get(keys.get(m.message_id)), m.mailbox):
            continue
        item = f"email:{m.message_id}"
        base = {"message_id": m.message_id}
        work = Path(tempfile.mkdtemp(prefix="att-", dir=_att_root(s)))
        try:
            try:
                saved = MS.save_attachments(
                    m.emlx_path,
                    work,
                    mail_root=s.mail_root,
                    max_bytes=FI.MAX_FILE_BYTES,
                    max_count=FI.MAX_PER_MESSAGE,
                )
            except (MS.MailStoreError, ConnectorTimeout) as e:
                out.append({**base, "state": "error", "reason": f"could not read the attachments: {e}"[:200]})
                continue
            for a in saved:
                name = str(a.get("name") or "attachment")
                if a.get("skipped") or not a.get("path"):
                    res = FI.HandIn(
                        "refused", name[:200], int(a.get("size") or 0), reason=str(a.get("skipped"))
                    )
                elif int(a.get("size") or 0) > budget:
                    res = FI.HandIn(
                        "refused", name[:200], int(a.get("size") or 0), reason="over this run's size budget"
                    )
                else:
                    try:
                        res = FI.hand_in(
                            s.home,
                            Path(a["path"]),
                            channel="mail",
                            original_name=name,
                            declared_type=a.get("content_type"),
                            item=item,
                            label=m.subject[:200],
                            source={
                                "message_id": m.message_id,
                                "sender_id": m.sender_address[:254],
                                "received_at": _local_iso(m.date_received),
                            },
                            inline=bool(a.get("inline")),
                            move=True,
                        )
                    except OSError as e:
                        res = FI.HandIn("refused", name[:200], reason=f"internal disk error: {e}"[:200])
                    if res.state == "handed":
                        budget -= res.size
                if res.state == "refused" and not res.reason.startswith("small inline image"):
                    try:
                        FI.record_refused(s.home, res, channel="mail", item=item, label=m.subject[:200])
                    except (OSError, FI.IntakeRefused):
                        pass
                out.append({**base, **res.as_dict()})
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return out[:200]


def _att_root(s: EngineSettings) -> Path:
    d = s.state_dir / "attachments"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


# ---- triage session (the restricted claude process; flags in engine/triage.py) -------------------

Tick = Callable[[], bool]


def run_triage(
    items: list[T.TriageItem],
    *,
    claude_bin: str,
    work_root: Path,
    today: str,
    tz: str,
    preferences: list[str] | None = None,
    model: str = T.DEFAULT_MODEL,
    timeout_s: int = T.DEFAULT_TIMEOUT_S,
    tick: Tick = lambda: True,
    poll_s: float = 5.0,
    prompt: str | None = None,
    profile: str | None = None,
    system_prompt: str = T.SYSTEM_PROMPT,
    keys: set[str] | None = None,
    awareness: str | None = None,
    trackers: list | None = None,
) -> T.TriageResult:
    """Run one triage session over up to T.MAX_ITEMS emails. Raises T.TriageError.
    W20: the web path passes its own `prompt`, `system_prompt` and item `keys` (same restrictions,
    same schema, same output check)."""
    if not items and prompt is None:
        return T.TriageResult([], [], 0.0, 0, 0, "none")
    if len(items) > T.MAX_ITEMS:
        raise T.TriageError(f"at most {T.MAX_ITEMS} emails per triage session")
    if prompt is None:
        prompt = T.build_prompt(
            items, today, tz, preferences or [], profile, awareness=awareness, trackers=trackers
        )
    cmd = T.build_command(claude_bin, model, system_prompt)
    work_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cwd = Path(tempfile.mkdtemp(prefix="triage-", dir=work_root))  # empty, 0700, removed below
    try:
        code, out, err = _invoke_triage(cmd, prompt, cwd, timeout_s, tick, poll_s)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if code is None:
        raise T.TriageError("lease lost; triage stopped")
    data = _parse_output(out or "")
    if data is None or code != 0 or data.get("is_error"):
        raise T.TriageError(session_error("triage session", data, code, err))
    answer, kind = data.get("structured_output"), "structured_output"
    if answer is None:  # fallback: the schema'd JSON came back as the text result
        answer, kind = data.get("result"), "result"
    obj = T.parse_output(
        answer,
        keys if keys is not None else {i.key for i in items},
        T.tracker_ids(trackers) if trackers else None,
    )
    return T.TriageResult(
        items=obj["items"],
        proposals=obj["proposals"],
        cost_usd=data.get("total_cost_usd"),
        num_turns=data.get("num_turns"),
        duration_ms=data.get("duration_ms"),
        raw_kind=kind,
    )


def awareness_sha(text: str) -> str:
    """sha256 of the brief text as the lease carried it (task 0086, A5)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _invoke_triage(cmd, prompt: str, cwd: Path, timeout_s: int, tick: Tick, poll_s: float):
    """(exit code, stdout, stderr); exit code None = lease lost. Kills the whole process group on
    timeout or lost lease."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=T.child_env(),
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout_s
    first = True
    try:
        while True:
            try:
                out, err = proc.communicate(
                    input=prompt if first else None,
                    timeout=min(poll_s, max(0.1, deadline - time.monotonic())),
                )
                return proc.returncode, out, err
            except subprocess.TimeoutExpired:
                first = False
                if time.monotonic() >= deadline:
                    out, err = _kill_group(proc)
                    return -1, out or "", (err or "") + f"\ntimed out after {timeout_s}s"
                if tick() is False:
                    _kill_group(proc)
                    return None, "", "lease lost"
    finally:
        if proc.poll() is None:
            _kill_group(proc)


# ---- harbor-mac ------------------------------------------------------------------------------------


class HarborMac:
    """Calls the installed helper with a JSON request on stdin. Never prompts: the helper checks
    authorization first and answers exit 3 instead (PA 6.3)."""

    def __init__(self, path: Path | str, timeout_s: float = X.HELPER_TIMEOUT_S):
        self.path = Path(path)
        self.timeout_s = timeout_s

    def call(
        self, group: str, cmd: str, params: dict | None = None, extra: list[str] | None = None
    ) -> X.HelperResult:
        if not self.path.is_file() or not os.access(self.path, os.X_OK):
            return X.HelperResult(3, {"ok": False, "error": "not_installed", "service": group})
        # task 0104 H1: a 1.5 command (mail junk/delete/block..., messages ...) on an older helper
        # is "not set up" (exit 3 helper_too_old), read from the binary's plist without running it.
        from agent_harbor import harbor_mac as HM

        old = HM.too_old(self.path, group, cmd)
        if old is not None:
            return X.HelperResult(3, old)
        argv =[str(self.path), group, cmd, *(extra or []), "--input", "-"]
        try:
            proc = subprocess.run(
                argv,
                input=json.dumps(params or {}, ensure_ascii=False),
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home())},
                check=False,
            )
        except subprocess.TimeoutExpired:
            return X.HelperResult(5, {"ok": False, "error": "timeout"})
        except OSError as e:
            return X.HelperResult(7, {"ok": False, "error": "exec_failed", "message": str(e)[:200]})
        # 0117 fix h: split on "\n" only. splitlines() also breaks at U+2028/U+2029 (and \x1c-\x1e,
        # \x85), which the helper may echo raw inside a JSON string (a subject, a text body).
        lines = [ln for ln in (proc.stdout or "").split("\n") if ln.strip(" \t\r")]
        try:
            data = json.loads(lines[-1]) if lines else {}
        except (ValueError, IndexError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("ok", proc.returncode == 0)
        return X.HelperResult(proc.returncode, data)
