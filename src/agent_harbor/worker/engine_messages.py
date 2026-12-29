"""Worker side of the text messages watcher (the design notes, 4.4, 4.6; task
0106 M1). Runs on the mini worker only, inside the worker LaunchAgent (its pinned Python holds
Full Disk Access); never in the coordinator, never over SSH. chat.db is read by
connectors/messages_store.py in a killable child process, read-only.

One engine task (lease mode "messages", built by messages_watch.lease from the tables) =
1. hard off: engine-connectors.json `messages_read: false` -> nothing read;
2. schema gate: no recorded passing `messages_schema` check -> nothing read (fail closed);
3. start-of-run self-check (4.6): chat.db exists and opens read-only, schema matches (inside
   the scan child), newest message < 48 h old or Messages running (Messages is started with
   `open -g -a Messages` when it is not running, design 3.3), once a day the account list from
   `harbor-mac messages status`. Any failure: one incident (coordinator side), the run stops,
   the cursor stays;
4. scan above the cursor; the first run is a silent baseline (cursor = max ROWID, no items);
5. contacts mapping (3.4) and the code-only filters of 4.4 that must run before any text leaves
   the probe: verification codes from short codes / unknown senders (the text is dropped here
   and never reaches a model, Telegram or a log), attachment-only texts from strangers, empty
   texts, muted chats;
6. the rest is handed to the triage contract M2 fills (`agent_harbor.messages.triage_items`,
   see TRIAGE_HOOK); M1 never calls a model.

The report (JSON in the completion's result) never contains a text: only metadata per item
(guid, handle, chat, service, sender kind, contact name as data, outcome).
"""

from __future__ import annotations

import importlib
import logging
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from agent_harbor.connectors import messages_store as MS
from agent_harbor.connectors._subproc import ConnectorTimeout

log = logging.getLogger("agent_harbor.worker.engine_messages")

STALE_AFTER_S = 48 * 3600  # design 4.6
CODE_DIGITS = re.compile(r"(?<!\d)\d{4,8}(?!\d)")
CODE_WORDS = re.compile(
    r"(code|c[oó]digo|otp|verification|verificaci[oó]n|verify|passcode|one[- ]time|pin\b|clave)",
    re.IGNORECASE,
)
# M2's worker function: triage_items(cfg, eng, items, tick) -> dict (no texts in the result)
TRIAGE_HOOK = ("agent_harbor.messages", "triage_items")
# M2 0108: the needs-reply close-by-code check (design 6.3), every run: check_replies(eng, path, state_dir)
REPLIES_HOOK = ("agent_harbor.messages", "check_replies")


def looks_like_code(text: str) -> bool:
    """4 to 8 digits near words like code, código, OTP, verification (design 4.4)."""
    return bool(text and CODE_DIGITS.search(text) and CODE_WORDS.search(text))


def messages_running() -> bool:
    try:
        r = subprocess.run(["/usr/bin/pgrep", "-x", "Messages"], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def launch_messages() -> None:
    """Start Messages in the background through LaunchServices (no AppleEvents, no TCC prompt)."""
    try:
        subprocess.run(
            ["/usr/bin/open", "-g", "-a", "Messages"], capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _contacts(values: list[str]) -> dict[str, list[dict]]:
    """handle -> contact records; never raises (a name is a nicety, design 3.4)."""
    from agent_harbor.connectors import contacts_store as CS

    try:
        return CS.who_many(values, timeout=5.0)
    except Exception:  # noqa: BLE001 - a missing / busy / changed Contacts store gives no names
        return {}


def _triage_hook(hook=TRIAGE_HOOK):
    try:
        mod = importlib.import_module(hook[0])
    except ImportError:
        return None
    fn = getattr(mod, hook[1], None)
    return fn if callable(fn) else None


def _hard_off(s) -> bool:
    from agent_harbor.engine import executor as X

    return X.hard_off(s.connectors, "messages_read")


def _age_s(iso_time: str | None, now: float) -> float | None:
    if not iso_time:
        return None
    try:
        return now - datetime.fromisoformat(iso_time.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _result(ok: bool, rep: dict, error: str | None = None):
    from agent_harbor.worker.engine_email import _result as R

    return R(ok, rep, error)


def _connected(a: dict) -> bool:
    """harbor-mac sends `connection_status` (the AppleScript `connection status` as text,
    actions.swift account_list): "connected". `connected: true` is kept for older fixtures."""
    return str(a.get("connection_status") or "").strip().lower() == "connected" or a.get("connected") is True


def account_status(helper, apple_id: str | None = None) -> dict:
    """Design 4.6 daily: `harbor-mac messages status` (read-only, the Automation grant). States:
    ok, signed_out (no enabled and connected iMessage account, or not his Apple ID), "needs helper
    1.6" (the installed helper has no `messages status`), unavailable (not authorized yet, any
    other helper error). Only signed_out is an incident."""
    res = helper.call("messages", "status", {})
    if not res.ok:
        if res.data.get("error") == "helper_too_old":
            # 0121: helper 1.4 (live at the 0119 deploy) has no `messages status` (added in 1.5).
            # Not a fault: the state says which helper brings it (stored as "account:<state>",
            # shown by `messages_watch status` and /texts status as is; at most 20 characters).
            from agent_harbor import harbor_mac as HM

            return {
                "state": f"needs helper {HM.short_version(HM.SHIPPED_VERSION)}",
                "code": res.code,
                "error": "helper_too_old",
                "installed": str(res.data.get("installed") or "")[:20],
            }
        return {"state": "unavailable", "code": res.code, "error": str(res.data.get("error") or "")[:100]}
    accounts = [a for a in (res.data.get("accounts") or []) if isinstance(a, dict)]
    imsg = [
        a
        for a in accounts
        if str(a.get("service") or a.get("service_type") or "").lower() == "imessage"
        and a.get("enabled") is True
        and _connected(a)
    ]
    sms = any(
        str(a.get("service") or a.get("service_type") or "").upper() in ("SMS", "RCS") for a in accounts
    )
    out = {"state": "ok", "imessage": len(imsg), "sms": sms}
    # task 0143: an enabled iMessage account whose connection status (or service type) Messages
    # could not read is "unknown", never "signed out": no false sign-out incident
    unread = [
        a
        for a in accounts
        if a.get("enabled") is True
        and any(k in str(a.get("unreadable") or "") for k in ("connection status", "service type"))
        and str(a.get("service") or a.get("service_type") or "").lower() in ("imessage", "")
    ]
    if not imsg and unread:
        return {"state": "unavailable", "error": "unreadable: " + str(unread[0].get("unreadable"))[:80]}
    if not imsg:
        out["state"] = "signed_out"
    elif apple_id and not any(
        str(a.get("description") or "").strip().lower() == apple_id.strip().lower() for a in imsg
    ):
        out["state"] = "signed_out"
        out["why"] = "another account"
    return out


def _sender_kind(handle: str, people: dict) -> tuple[str, str | None, str | None]:
    if MS.is_short_code(handle):
        return "short_code", None, None
    rows = people.get(handle) or []
    if len(rows) == 1:
        return (
            "contact",
            str(rows[0].get("name") or "")[:200] or None,
            str(rows[0].get("id") or "")[:200] or None,
        )
    return "unknown", None, None


def _filter(it: dict, muted: set[str]) -> str | None:
    """The probe's own filters (design 4.4): a reason, or None (hand to triage)."""
    stranger = it["sender_kind"] in ("short_code", "unknown")
    if it["chat_guid"] and it["chat_guid"] in muted:
        return "muted"
    if stranger and looks_like_code(it.get("text") or ""):
        return "code"
    if it["text_state"] == "empty":
        if it["attachments"] and stranger:
            return "attachment_only"
        if not it["attachments"]:
            return "empty"
    return None


def _meta(it: dict, state: str, reason: str | None) -> dict:
    """What the coordinator gets for one text: never the words (T3, decision 13)."""
    return {
        "key": it.get("key"),
        "guid": it["guid"],
        "rowid": it["rowid"],
        "when": it["when"],
        "handle": it["handle"],
        "service": it["service"],
        "chat_guid": it["chat_guid"],
        "is_group": it["is_group"],
        "group_name": it["group_name"],
        "participants": it["participants"],
        "sender_kind": it["sender_kind"],
        "contact_name": it.get("contact_name"),
        "contact_ref": it.get("contact_ref"),
        "attachments": len(it["attachments"]),
        "text_state": it["text_state"],
        "state": state,
        **({"reason": reason} if reason else {}),
    }


def run_messages(
    cfg,
    eng: dict,
    s,
    tick=lambda: True,
    *,
    path=None,
    running=None,
    launcher=None,
    contacts=None,
    helper=None,
    now: float | None = None,
):
    """Entry point from worker/engine_email.run_engine_task (lease mode "messages")."""
    now = time.time() if now is None else now
    running = running or messages_running  # looked up per call (tests replace the module's)
    launcher = launcher or launch_messages
    contacts = contacts or _contacts
    person, scope = str(eng.get("person") or ""), str(eng.get("scope") or "")
    rep: dict = {
        "mode": "messages",
        "job_id": eng.get("job_id"),
        "run_id": eng.get("run_id"),
        "person": person,
        "scope": scope,
        "cursor": None,  # None: do not move the cursor
        "texts": [],
        "self_check": {},
        "connectors": {},
    }
    if not person or not scope:
        return _result(False, rep, "messages lease without person/scope; refused")
    if _hard_off(s):
        rep["gate"] = "hard_off"
        return _result(True, rep)
    p = Path(path) if path else MS.default_path()
    if not p.is_file():
        rep["incident"] = {"kind": "self_check", "reason": "chat.db missing"}
        return _result(False, rep, "self-check: chat.db missing")
    if MS.gate_passed(s.state_dir) is None:
        rep["gate"] = "schema_not_checked"  # fail closed until preview messages_schema passes
        return _result(True, rep)
    cur = eng.get("cursor") if isinstance(eng.get("cursor"), dict) else None
    try:
        res = MS.scan(
            person,
            scope,
            after_rowid=None if cur is None else int(cur.get("last_rowid") or 0),
            file_id=cur.get("file_id") if cur else None,
            path=p,
            seen=[k for k in (eng.get("seen") or []) if isinstance(k, str)],
            state_dir=s.state_dir,
            now=now,
        )
    except MS.MessagesStoreBusy:
        rep["retry"] = "chat.db busy"
        return _result(True, rep)
    except MS.MessagesStoreNotChecked:
        rep["gate"] = "schema_not_checked"
        return _result(True, rep)
    except MS.MessagesStoreFormatChanged as e:
        rep["connectors"]["messages_store"] = {"state": "failing", "reason": str(e)[:300]}
        rep["incident"] = {"kind": "format_changed", "reason": str(e)[:300]}
        return _result(False, rep, str(e)[:300])
    except (MS.MessagesStoreUnavailable, MS.MessagesStoreRefused) as e:
        rep["incident"] = {"kind": "self_check", "reason": str(e)[:300]}
        return _result(False, rep, f"self-check: {e}"[:300])
    except ConnectorTimeout as e:
        return _result(False, rep, f"chat.db read timed out: {e}"[:300])
    d = res.data
    # self-check, freshness (4.6): a quiet period alone is fine while Messages runs
    is_running = running()
    if not is_running:
        launcher()
        rep["self_check"]["launched"] = True
    age = _age_s(d.get("newest_at"), now)
    rep["self_check"].update(newest_age_h=None if age is None else round(age / 3600, 1), running=is_running)
    if (age is None or age > STALE_AFTER_S) and not is_running:
        rep["incident"] = {
            "kind": "self_check",
            "reason": "chat.db has nothing newer than 48 h and Messages was not running",
        }
        return _result(False, rep, "self-check: chat.db stale and Messages not running")
    if eng.get("account_check"):
        if helper is None:
            from agent_harbor.worker.engine_email import HarborMac

            helper = HarborMac(s.helper)
        acct = account_status(helper, eng.get("apple_id") if isinstance(eng.get("apple_id"), str) else None)
        rep["account"] = acct
        if acct["state"] == "signed_out":
            rep["incident"] = {
                "kind": "signed_out",
                "reason": acct.get("why") or "no connected iMessage account",
            }
            return _result(False, rep, "self-check: Messages on the mini is not signed in")
    rep["self_check"]["ok"] = True
    rep.update(baseline=d["baseline"], rescan=d["rescan"], has_more=d["has_more"], skipped=d["skipped"])
    replies = None if d["baseline"] else _triage_hook(REPLIES_HOOK)
    if replies is not None:  # M2 0108: yes/no and the time of his later message, never the text
        try:
            rep["replied"] = replies(eng, p, s.state_dir) or {}
        except Exception:  # noqa: BLE001 - a reply check never costs the probe
            log.exception("messages reply check failed")
    if d["baseline"]:
        rep["cursor"] = d["cursor"]
        rep["baseline_rowid"] = d["max_rowid"]
        log.info("messages job %s: baseline at ROWID %s", eng.get("job_id"), d["max_rowid"])
        return _result(True, rep)
    items = d["items"]
    handles = sorted(
        {h for it in items for h in [it["handle"], *it["participants"]] if h and not MS.is_short_code(h)}
    )
    people = contacts(handles) if handles else {}
    muted = {str(g) for g in (eng.get("muted") or []) if isinstance(g, str)}
    handed: list[dict] = []
    counts = {"new": 0, "filtered": 0}
    for it in items:
        kind, name, ref = _sender_kind(it["handle"], people)
        it.update(sender_kind=kind, contact_name=name, contact_ref=ref)
        it["participant_names"] = {
            h: rows[0].get("name") for h in it["participants"] if len(rows := people.get(h) or []) == 1
        }
        reason = _filter(it, muted)
        if reason is not None:
            if reason == "code":  # the code never leaves the probe: words and context dropped
                it["text"], it["context"] = "", []
            counts["filtered"] += 1
            rep["texts"].append(_meta(it, "filtered", reason))
            continue
        it["key"] = f"t{len(handed) + 1}"
        handed.append(it)
    hook = _triage_hook() if handed else None
    if hook is not None:
        try:
            tri = hook(cfg, {**eng, "store": {"path": str(p), "state_dir": str(s.state_dir)}}, handed, tick)
        except Exception as e:  # noqa: BLE001 - nothing marked seen, cursor kept: retried next run
            log.exception("messages triage failed")
            rep["texts"], rep["cursor"] = [], None
            return _result(False, rep, f"triage: {type(e).__name__}: {e}"[:300])
        if isinstance(tri, dict) and tri.get("wait"):
            # M2 0108: a deterministic wait (quiet hours, batch window, budget, memory): nothing is
            # marked seen and the cursor stays, so the same texts are read again next run
            rep["texts"], rep["cursor"], rep["retry"] = [], None, str(tri["wait"])[:200]
            return _result(True, rep)
        rep["triage"] = tri if isinstance(tri, dict) else None
        state = "new"
    else:
        state = "untriaged"  # M2 not shipped: recorded as seen, never triaged later (no backlog)
    for it in handed:
        counts["new"] += 1
        rep["texts"].append(_meta(it, state, None))
    rep["counts"] = counts
    rep["cursor"] = d["cursor"]
    return _result(True, rep)


# ---- previews (worker side; called through messages_watch.preview_run) --------------------------------


def preview_schema(cfg, eng: dict, s, *, path=None) -> dict:
    """`messages_schema`: PRAGMA table_info only, no rows. A pass opens the reader's gate."""
    if _hard_off(s):
        return {
            "text": "messages_schema: messages_read is hard off in engine-connectors.json; nothing read",
            "model_run": False,
        }
    r = MS.schema_check(path or MS.default_path(), state_dir=s.state_dir)
    lines = [f"messages_schema: {'OK' if r.ok else 'FAILED'}: {r.text}"]
    tables = r.data.get("tables") or {}
    for t, need in MS.REQUIRED_COLUMNS.items():
        have = set(tables.get(t) or ())
        missing = sorted(need - have)
        lines.append(
            f"  {t}: {len(have)} columns"
            + (f", missing {', '.join(missing)}" if missing else ", needed columns present")
        )
    lines.append("reader gate: " + ("open" if r.ok else "closed (the watcher reads nothing)"))
    return {"text": "\n".join(lines), "model_run": False}


def preview_scan(cfg, eng: dict, s, *, path=None, now: float | None = None) -> dict:
    """`messages_scan`: counts only (no handles, no texts); the cursor is never moved."""
    if _hard_off(s):
        return {
            "text": "messages_scan: messages_read is hard off in engine-connectors.json; nothing read",
            "model_run": False,
        }
    data = eng.get("data") if isinstance(eng.get("data"), dict) else {}
    cur = data.get("cursor") if isinstance(data.get("cursor"), dict) else None
    try:
        r = MS.scan(
            str(eng.get("person") or ""),
            str(eng.get("scope") or ""),
            after_rowid=None if cur is None else int(cur.get("last_rowid") or 0),
            file_id=cur.get("file_id") if cur else None,
            path=path or MS.default_path(),
            seen=[k for k in (data.get("seen") or []) if isinstance(k, str)],
            state_dir=s.state_dir,
            now=now,
        )
    except (MS.MessagesStoreError, ConnectorTimeout, ValueError) as e:
        return {"text": f"messages_scan: not read: {e}", "model_run": False}
    d = r.data
    if d["baseline"]:
        text = (
            f"messages_scan: no cursor yet. The first watcher run is a silent baseline: cursor = max ROWID"
            f" {d['max_rowid']}, 0 triage items, 0 signals. Newest message {d.get('newest_at') or '-'}."
        )
        return {"text": text, "model_run": False}
    items = d["items"]
    by_service: dict[str, int] = {}
    for it in items:
        by_service[it["service"] or "?"] = by_service.get(it["service"] or "?", 0) + 1
    lines = [
        f"messages_scan: {len(items)} incoming text(s) above the cursor (cursor untouched)",
        f"  rescan (24 h): {d['rescan']}; more than one batch: {d['has_more']};"
        f" own/tapbacks skipped: {d['skipped']}",
        f"  by service: {', '.join(f'{k} {v}' for k, v in sorted(by_service.items())) or '-'}",
        f"  groups: {sum(1 for it in items if it['is_group'])}; short codes: "
        f"{sum(1 for it in items if MS.is_short_code(it['handle']))}",
        f"  code-like (filtered from strangers): {sum(1 for it in items if looks_like_code(it['text']))}",
        f"  unreadable: {sum(1 for it in items if it['text_state'] == 'unreadable')}; empty: "
        f"{sum(1 for it in items if it['text_state'] == 'empty')}",
        f"  max ROWID {d['max_rowid']}; newest message {d.get('newest_at') or '-'}",
    ]
    return {"text": "\n".join(lines), "model_run": False}
