"""Sending a text: the approval card [Send] [Edit] [No] bound to the payload hash, the recipient
allowlist and the post-send check (the design notes;
handoff 2026-10-29 section 3 decision 3 and section 5 item 3; contract by N0 0099, filled by M4
0109; the helper side is H1's harbor-mac 1.5 `messages send`).

Coordinator-safe: sqlite, pydantic and the standard library only. Nothing here starts a process
or reads chat.db or Contacts (CLAUDE.md Rule 1); the worker side (contacts resolution, the helper
call, the chat.db check) is agent_harbor.worker.messages_send_worker, run by `harbor-messages`.

The flow (design 5.2, chat):
1. `harbor-messages propose --to NAME|NUMBER|EMAIL (or --chat GUID) --body-file -` (worker):
   Contacts resolve the name to one handle (more than one: an Ask question with the options; not
   in Contacts: allowed as a typed number with a warning line on the card; short codes never);
   the service is the last chat's, else iMessage. The engine op `text_send` phase `propose`
   checks it here (`check_proposal`), then the CLI writes the Ask approval with the `message`
   object; `ask.AskDesk.park` checks it again and Pilot posts the card (messages_card), bound to
   ask_request.send_hash = harbor-mac's hash of {action, to, chat, service, body}
   (harbor_mac.messages_hash: the helper's own byte-for-byte rule, never reimplemented here).
2. [Send]: the task resumes with `harbor-messages send --approval ask-<n>` (review r2: the check
   phase answers with the approved card's own text, so no model copies the body). The CLI asks
   `text_send` phase `check` (`check_send`: approved, unexpired, unused, hash equal,
   answered by the scope's owner, switches, access.messages.*), then runs the helper
   (which checks the approval again and burns it), then reads chat.db for up to 30 s (the
   post-send check, worker), then reports with phase `report` (`post_send_check`): right chat =
   done ("Sent to Andy 14:32."); another chat = incident, access.messages.send turned off at once,
   Pilot says which chat got it; not seen = outcome_unknown, never retried. A helper older than
   1.5, or without the Messages grant, is exit 3 = needs_setup (F1 records it, F2 parks and reruns
   after the morning swap); nothing is sent.
3. [Edit]: he replies with the new text; a new card (new payload, new hash). [No]: nothing.
From triage (M2's `text_reply`): `propose(..., asks=co.asks, task_id=<its own parked task>)`.

No count limits (task 0143b, by design; every text
already needs his approval tap, which is the real control). Body 1-1,000
characters (the helper's rule). Groups need access.messages.groups; SMS/RCS need
access.messages.sms. autonomy.text_reply is fixed `ask` (RISKY_TYPES): every send is a card.
Switch `messages_send`; engine-connectors.json `messages_send: false` is a hard off.

Contract (N0, kept; keyword extras optional):

    payload(person, scope, *, to="", chat="", body, service="") -> dict
    propose(c, person, scope, *, to="", chat="", body, task_id=None, service="", name=None,
            match=None, participants=None, question=None, why=None, asks=None, agent_id=None,
            caller=None) -> Result
    post_send_check(c, person, scope, approval_id, *, payload, report, owner_user_id=None) -> Result

Engine op `text_send` (mutating; Shelly, personal scopes): phases propose | check | report.
No text is stored outside the Ask row (design 3.5): ledger rows keep the body's sha256 only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_harbor import harbor_mac as HM
from agent_harbor import messages_card as MC
from agent_harbor.awareness._contract import Result

log = logging.getLogger("agent_harbor.messages_send")

AVAILABLE_OPS: frozenset[str] = frozenset({"text_send"})
SWITCH = "messages_send"
CONNECTOR_KEY = "messages_send"
ACTION = HM.MESSAGES_SEND  # 'messages.send'
MAX_BODY = HM.MAX_TEXT_BODY  # 1000
POST_CHECK_S = 30.0  # design 5.4: the worker reads chat.db for up to 30 s
INCIDENT_SERVICE = "harbor_messages"
GUARD_ACTOR = "messages_send_guard"
OP = "text_send"
_APPROVAL = re.compile(r"^(ask-[0-9]{1,12}|[A-Za-z0-9_-]{1,64})$")
# helper outcomes that count as a send (sends_since) (the helper was asked and did not refuse)
COUNTED = ("sent", "wrong_chat", "outcome_unknown")


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _conn(c):
    return c if isinstance(c, sqlite3.Connection) else getattr(c, "conn", c)


def _need(person: str, scope: str) -> None:
    if not person or not scope:
        raise ValueError("person and scope are required")


# ---- switches, person and scope -------------------------------------------------------------------


def connectors_path():
    from agent_harbor import mail_actions as MA  # the same engine-connectors.json lookup

    return MA.connectors_path()


def off_reason() -> str | None:
    """Why sending texts is off right now, or None."""
    from agent_harbor.awareness import switches as SW
    from agent_harbor.engine import executor as X

    if X.hard_off(connectors_path(), CONNECTOR_KEY):
        return "sending texts is off in engine-connectors.json"
    if not SW.default().enabled(SWITCH):
        return "sending texts is switched off"
    return None


def resolve_person(c, scope: str | None) -> str:
    """The person of a scope: the profile's, else the name in 'personal:<name>', else the owner of
    the accounts (the mini's Messages account is his, design 10)."""
    from agent_harbor import profile as PF
    from agent_harbor.awareness import access as AC

    p = PF.person_of_scope(_conn(c), scope)
    if p:
        return p
    if scope and ":" in scope:
        return scope.split(":", 1)[1]
    return AC.ACCOUNTS_PERSON


def settings_scope(person: str, scope: str | None) -> str:
    from agent_harbor.awareness import access as AC

    return AC.settings_scope(person, scope)


def _setting(c, person: str, scope: str, key: str):
    from agent_harbor.awareness import settings as S

    try:
        return S.effective(c, person, settings_scope(person, scope), key)
    except (KeyError, sqlite3.Error):
        return None


# ---- payload ---------------------------------------------------------------------------------------


def payload(person: str, scope: str, *, to: str = "", chat: str = "", body: str, service: str = "") -> dict:
    """The canonical JSON harbor-mac hashes (action 'messages.send'); raises harbor_mac.PayloadError
    for anything the helper would refuse (a short code: error 'recipient_short_code')."""
    _need(person, scope)
    return HM.messages_payload(to=to or "", chat=chat or "", service=service or "iMessage", body=body)


def recipient(p: dict) -> str:
    return p.get("chat") or p.get("to") or ""


def body_sha(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


# ---- the checks ------------------------------------------------------------------------------------


def _messages_job(c, scope: str):
    try:
        rows = (
            _conn(c)
            .execute(
                "SELECT job_id, config FROM job WHERE kind='watch'"
                " AND status IN ('active','paused','failing')"
            )
            .fetchall()
        )
    except sqlite3.Error:
        return None
    for r in rows:
        try:
            cfg = json.loads(r[1] or "{}")
        except ValueError:
            continue
        if isinstance(cfg, dict) and cfg.get("source") == "messages":
            return int(r[0])
    return None


def access_reason(c, person: str, scope: str, p: dict) -> str | None:
    """access.messages.* (design 9) and the watcher's account check (signed out = blocked)."""
    if _setting(c, person, scope, "access.messages.send") is not True:
        return "sending texts is turned off (access.messages.send); only Owner can turn it back on"
    if p.get("chat") and _setting(c, person, scope, "access.messages.groups") is not True:
        return "group texts are turned off (access.messages.groups)"
    if p.get("service") in ("SMS", "RCS") and _setting(c, person, scope, "access.messages.sms") is not True:
        return "SMS texts are turned off (access.messages.sms)"
    job = _messages_job(c, scope)
    if job is not None:
        from agent_harbor import messages_watch as MW

        try:
            if MW.send_blocked(_conn(c), job):
                return "Messages on the mini is not signed in as Owner; sending is blocked"
        except sqlite3.Error:
            pass
    return None


def sends_since(c, scope: str, since: datetime, rcpt: str | None = None) -> int:
    """Sends since `since` (a count for reports; no limit reads it since task 0143b). Review r2
    should-fix 7: counted from the `check` rows,
    which the coordinator writes itself right before the helper runs (one per approval, see
    `already_checked`), not from the session's own report: a skipped report, a false helper_code
    or a send still inside its 30 s chat.db check all count. A check whose helper then refused is
    counted too (fail closed). Every scope counts: the mini has one Messages account (his), so the
    limits are his, whichever scope the session's ticket carries; `scope` is kept for the contract."""
    sql = (
        "SELECT COUNT(*) FROM engine_action WHERE type=? AND created_at >= ? AND state='done'"
        " AND json_extract(payload, '$.phase') = 'check'"
    )
    args: list = [OP, _now_iso(since)]
    if rcpt is not None:
        sql += " AND json_extract(payload, '$.recipient') = ?"
        args.append(rcpt)
    try:
        return int(_conn(c).execute(sql, args).fetchone()[0])
    except sqlite3.Error:
        return 0


def owner_addresses() -> list[str]:
    """His own addresses, read by the coordinator from the same allowlist file the worker reads
    (`owner_addresses` in <HARBOR_HOME>/config/mail-allowlist.json; missing, empty or malformed:
    the defaults). Same rule as engine.probe_mail.read_owner_addresses, kept here because that
    module pulls in the mail connector (child processes, worker side; Rule 1). Internal disk,
    small file: a plain read."""
    import os
    from pathlib import Path

    from agent_harbor.owner_addresses import OWNER_ADDRESSES

    path = os.environ.get("HARBOR_MAIL_ALLOWLIST")
    if not path:
        home = os.environ.get("HARBOR_HOME") or str(Path.home() / "agent-harbor")
        path = str(Path(home) / "config" / "mail-allowlist.json")
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        data = None
    got = data.get("owner_addresses") if isinstance(data, dict) else None
    addrs = (
        [a.strip() for a in got if isinstance(a, str) and "@" in a and a.strip()]
        if isinstance(got, list)
        else []
    )
    return [a.lower() for a in (addrs or list(OWNER_ADDRESSES))]


def is_own_address(handle: str) -> bool:
    return bool(handle) and handle.strip().lower() in owner_addresses()


def _handle_row(c, person: str, scope: str, handle: str) -> tuple[str, str | None] | None:
    """(sender_kind, contact_name) of this handle in M1's cache (text_handle), or None."""
    try:
        r = (
            _conn(c)
            .execute(
                "SELECT sender_kind, contact_name FROM text_handle WHERE person=? AND scope=? AND handle=?",
                (person, scope, handle),
            )
            .fetchone()
        )
    except sqlite3.Error:
        return None
    return (r[0], r[1]) if r else None


def _known_handle(c, person: str, scope: str, handle: str) -> str | None:
    """text_handle's sender_kind for this handle (M1's cache), or None."""
    r = _handle_row(c, person, scope, handle)
    return r[0] if r else None


def _group(c, person: str, scope: str, guid: str):
    try:
        return (
            _conn(c)
            .execute(
                "SELECT display_name, participants FROM text_chat WHERE person=? AND scope=? AND chat_guid=?",
                (person, scope, guid),
            )
            .fetchone()
        )
    except sqlite3.Error:
        return None


def check_proposal(
    c, person: str, scope: str, obj, *, now: datetime | None = None
) -> tuple[dict | None, str | None]:
    """(the canonical `message` object, None) or (None, why not). Authoritative check of a card
    (AskDesk.park and the `propose` phase); the model's own words never reach the card."""
    _need(person, scope)
    if not isinstance(obj, dict):
        return None, "the text must be an object with to (or chat), service and body"
    extra = set(obj) - set(MC.FIELDS) - {"warning"}
    if extra:
        return None, "unknown fields in the text: " + ", ".join(sorted(extra))[:100]
    why = off_reason()
    if why:
        return None, why
    try:
        p = payload(
            person,
            scope,
            to=str(obj.get("to") or ""),
            chat=str(obj.get("chat") or ""),
            body=obj.get("body") if isinstance(obj.get("body"), str) else "",
            service=str(obj.get("service") or ""),
        )
    except HM.PayloadError as e:
        if e.error == "recipient_short_code":
            return None, "short codes are never texted (no replies to STOP/YES/code numbers)"
        if e.error == "body_too_long":
            return None, f"the text is longer than {MAX_BODY} characters"
        return None, str(e)
    t: dict = {"service": p["service"], "body": p["body"]}
    if p["chat"]:
        t["chat"] = p["chat"]
        t["match"] = "group"
        g = _group(c, person, settings_scope(person, scope), p["chat"])
        parts = obj.get("participants") if isinstance(obj.get("participants"), list) else []
        if g is not None:  # M1's own record of the group beats what the session says
            try:
                parts = json.loads(g[1] or "[]")
            except ValueError:
                parts = []
            name = MC.clean_name(g[0]) or MC.clean_name(obj.get("name"))
        else:
            name = MC.clean_name(obj.get("name"))
        parts = [MC.clean_name(x) for x in parts if isinstance(x, str)][: MC.MAX_PARTICIPANTS]
        parts = [x for x in parts if x]
        if not parts:
            return None, "a group text needs the group's participants (harbor-messages propose --chat)"
        t["participants"] = parts
        if name:
            t["name"] = name
    else:
        t["to"] = p["to"]
        # Review r2 should-fix 4 and 5: "from your Contacts" and the name on the card come only from
        # M1's own cache of this handle (text_handle, read from Contacts by the watcher), never from
        # what the session or the ask file says. A contact claim for a handle the cache does not
        # confirm is shown typed, with the warning line; a handle the cache knows as a contact is
        # shown as that contact even when the caller passed no name (triage and /texts reply cards).
        claim = obj.get("match") if obj.get("match") in ("contact", "own", "typed") else "typed"
        known = _handle_row(c, person, settings_scope(person, scope), p["to"])
        name = None
        if known is not None and known[0] == "contact":
            match = "contact"
            name = MC.clean_name(known[1])
        elif claim == "own" and is_own_address(p["to"]):
            # review r2b should-fix 1: "own" only when the coordinator itself finds the handle in
            # his addresses (the mail allowlist file), never on the session's or ask file's word
            match = "own"
        else:
            match = "typed"
        t["match"] = match
        if name:
            t["name"] = name
    why = access_reason(c, person, scope, p)
    if why:
        return None, why
    if t.get("match") == "typed":
        t["warning"] = True
    return t, None


def ask_body(
    t: dict,
    *,
    question: str | None = None,
    why: str | None = None,
    caller: str | None = None,
    scope: str | None = None,
    summary: str | None = None,
    resend_of: str | None = None,
) -> dict:
    """The Ask approval for a checked `message` object (the CLI writes it to the run's ask file;
    `propose` parks it directly). `resend_of` (task 0143): the failed approval this card re-offers;
    AskDesk.park checks it (resend_info) before the card says "not sent"."""
    who = t.get("name") or (t.get("to") if t.get("to") else "the group")
    out = {
        "question": (question or f"Send this text to {who}?")[:800],
        "kind": "approval",
        "why": (why or None) and str(why)[:300],
        "action": {"tool": ACTION, "text": MC.render(t)[:2000], "summary": (summary or f"Text {who}")[:300]},
        MC.KEY: {k: t[k] for k in MC.FIELDS if k in t},
    }
    if caller:
        out["caller"] = caller
    if scope:
        out["scope"] = scope
    if resend_of:
        out["resend_of"] = resend_of
    return out


# ---- propose (chat CLI and M2's triage executor) ---------------------------------------------------


def propose(
    c,
    person: str,
    scope: str,
    *,
    to: str = "",
    chat: str = "",
    body: str,
    task_id=None,
    service: str = "",
    name: str | None = None,
    match: str | None = None,
    participants: list[str] | None = None,
    question: str | None = None,
    why: str | None = None,
    asks=None,
    agent_id: str | None = None,
    caller: str | None = None,
    resend_of: str | None = None,
) -> Result:
    """An approval card for one text; never sends. With `asks` (the coordinator's AskDesk) and the
    `task_id` of a chat task, the card is posted at once (the task parks; [Send] resumes it and the
    session runs `harbor-messages send`). Without them the checked Ask body comes back in
    data["ask"] for the caller to post. Refusals: ok False with the reason (data error 'refused')."""
    _need(person, scope)
    obj = {
        "to": to,
        "chat": chat,
        "service": service or "iMessage",
        "body": body,
        "name": name,
        "match": match,
        "participants": participants or [],
    }
    obj = {k: v for k, v in obj.items() if v not in (None, "", [])}
    t, reason = check_proposal(c, person, scope, obj)
    if t is None:
        return Result(False, f"Not proposed: {reason}.", {"error": "refused", "reason": reason})
    body_ = ask_body(t, question=question, why=why, caller=caller, scope=scope, resend_of=resend_of)
    data = {"message": t, "payload_hash": MC.send_hash(t), "ask": body_}
    if asks is not None and task_id is not None:
        ok = asks.park(
            agent_id or "mini-worker", {"task_id": int(task_id), "execution_id": None}, {"ask": body_}
        )
        if not ok:
            return Result(False, "The card was refused (see Pilot's note).", {**data, "error": "refused"})
        return Result(
            True, "Card posted; nothing is sent until Owner taps Send.", {**data, "parked": True}
        )
    return Result(True, "Card ready; nothing is sent until Owner taps Send.", data)


# ---- before the helper: the approval -----------------------------------------------------------------


def _owner_id(owner_user_id) -> int:
    if owner_user_id is not None:
        return int(owner_user_id)
    from agent_harbor.config import AUTHORIZED_USER_ID

    return int(AUTHORIZED_USER_ID)


def check_approval(c, approval: str, p: dict, owner_user_id=None, now: datetime | None = None) -> str | None:
    """None when `approval` is an approved, unexpired, unused messages.send approval of exactly
    this payload (the helper's hash), answered by the scope's owner; else why not."""
    if not approval or not _APPROVAL.match(str(approval)):
        return "no approval"
    conn = _conn(c)
    row = conn.execute(
        "SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval"
        " WHERE approval_id=?",
        (approval,),
    ).fetchone()
    if row is None:
        return "unknown approval"
    if row[0] != ACTION:
        return "the approval is not for a text"
    if row[1] != HM.payload_hash(p):
        return "the text or recipient changed after the approval (a new card is needed)"
    if row[2] != "approved":
        return f"the approval is {row[2]}"
    if row[4] is not None:
        return "the approval was already used"
    if int(row[3] or 0) <= int((now or datetime.now(UTC)).timestamp()):
        return "the approval expired"
    if approval.startswith("ask-"):
        ask = conn.execute(
            "SELECT answered_by FROM ask_request WHERE ask_id=?", (int(approval[4:]),)
        ).fetchone()
    else:
        ask = conn.execute(
            "SELECT a.answered_by FROM engine_approval e JOIN ask_request a ON a.ask_id = e.ask_id"
            " WHERE e.approval_id=?",
            (approval,),
        ).fetchone()
    if ask is None or ask[0] != f"telegram:{_owner_id(owner_user_id)}":
        return "the approval was not given by the owner"
    return None


def approval_task(c, approval: str) -> int | None:
    """The task an approval belongs to: its card's ask_request.task_id (the engine path's
    engine_approval via its ask). None when unknown."""
    conn = _conn(c)
    try:
        if approval.startswith("ask-") and approval[4:].isdigit():
            r = conn.execute(
                "SELECT task_id FROM ask_request WHERE ask_id=?", (int(approval[4:]),)
            ).fetchone()
        else:
            r = conn.execute(
                "SELECT a.task_id FROM engine_approval e JOIN ask_request a ON a.ask_id = e.ask_id"
                " WHERE e.approval_id=?",
                (approval,),
            ).fetchone()
    except sqlite3.Error:
        return None
    return int(r[0]) if r and r[0] is not None else None


def task_reason(c, approval: str, task_id) -> str | None:
    """Review r2b should-fix 2: an approval is used only by its own task. The card parks the task
    that proposed it (chat CLI, and M2's triage executor, which proposes with its own parked
    task_id), and [Send] resumes that same task, so the legitimate caller always matches. Any
    other session (even in the same scope, guessing ask-<n>) is refused. Fails closed."""
    want = approval_task(c, approval)
    if want is None or task_id is None or int(task_id) != want:
        return "this approval belongs to another task (only the task that asked can send it)"
    return None


def already_checked(c, approval: str) -> bool:
    """A done `check` row for this approval exists (the coordinator let the helper run once)."""
    try:
        r = (
            _conn(c)
            .execute(
                "SELECT 1 FROM engine_action WHERE type=? AND state='done'"
                " AND json_extract(payload, '$.phase') = 'check' AND json_extract(payload, '$.approval') = ?"
                " LIMIT 1",
                (OP, approval),
            )
            .fetchone()
        )
    except sqlite3.Error:
        return True  # cannot tell: fail closed
    return r is not None


def check_send(
    c, person: str, scope: str, approval: str, p: dict, *, owner_user_id=None, now: datetime | None = None
) -> str | None:
    """Everything the coordinator checks right before the helper runs (the helper checks the
    approval again and burns it)."""
    _need(person, scope)
    return (
        off_reason()
        or check_approval(c, approval, p, owner_user_id, now)
        or ("this approval was already used for a send" if already_checked(c, approval) else None)
        or access_reason(c, person, scope, p)
    )


# ---- after the helper: the post-send check (design 5.4) ------------------------------------------


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["right", "wrong", "none", "skipped"]
    guid: str | None = Field(default=None, max_length=100)
    chat_guid: str | None = Field(default=None, max_length=200)
    handle: str | None = Field(default=None, max_length=254)
    name: str | None = Field(default=None, max_length=100)
    at: str | None = Field(default=None, max_length=40)


class SendReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    helper_code: int = Field(ge=-1, le=255)
    error: str | None = Field(default=None, max_length=80)
    check: Check = Field(default_factory=lambda: Check(state="skipped"))


# Task 0143: helper errors (code 7) that harbor-mac >= 1.6.1 reports only when the AppleScript
# returned BEFORE its send line ran (`sent: false`): nothing went out.
NOT_SENT_ERRORS = ("not_sent", "service_mismatch")
# An older helper's script error: the reads and the send ran in one handler, so the failing step is
# unknown. Never treated as "not sent" (the -10000 could come from the send line itself).
UNSURE_ERRORS = ("messages_script_failed",)
# outcomes after which the exact text gets one re-approval card ([Send] [Drop], task 0143)
NOTHING_SENT = ("not_sent", "service_unavailable", "needs_setup", "refused")
MAYBE_SENT = ("script_failed",)
# 0143e: a policy refusal by the helper gets no re-send card (the same text would be refused again)
REAPPROVE = tuple(o for o in NOTHING_SENT if o != "refused") + MAYBE_SENT


def outcome(rep: SendReport) -> str:
    """The ledger outcome of one helper attempt plus its chat.db check."""
    if rep.helper_code == 0:
        return {"right": "sent", "wrong": "wrong_chat"}.get(rep.check.state, "outcome_unknown")
    if rep.helper_code == 3:
        return "needs_setup"  # helper_too_old / not_installed / not authorized: nothing was sent
    if rep.helper_code == 5:
        return "outcome_unknown"  # timed out after the burn: may have gone out, never retried
    if rep.helper_code == 7 and rep.error == "service_unavailable":
        return "service_unavailable"
    if rep.helper_code == 7 and rep.error in NOT_SENT_ERRORS:
        return "not_sent"
    if rep.helper_code == 7 and rep.error in UNSURE_ERRORS:
        return "script_failed"
    return "refused" if rep.helper_code in (2, 4) else "failed"


def _hm(at: str | None) -> str:
    try:
        from zoneinfo import ZoneInfo

        from agent_harbor.engine import jobs as J

        dt = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        return dt.astimezone(ZoneInfo(J.local_tz_name())).strftime("%H:%M")
    except (TypeError, ValueError, KeyError):
        return datetime.now().strftime("%H:%M")


def _who(t: dict | None, p: dict) -> str:
    if t and t.get("name"):
        return t["name"]
    return MC.pretty_handle(p.get("to") or "") or "the group"


def _card_of(c, approval: str) -> dict | None:
    if not approval.startswith("ask-"):
        return None
    r = _conn(c).execute("SELECT action FROM ask_request WHERE ask_id=?", (int(approval[4:]),)).fetchone()
    try:
        a = json.loads(r[0]) if r and r[0] else {}
    except ValueError:
        return None
    return a.get(MC.KEY) if isinstance(a.get(MC.KEY), dict) else None


def _burn(c, approval: str, now: str) -> None:
    conn = _conn(c)
    if approval.startswith("ask-"):
        conn.execute(
            "UPDATE ask_request SET send_used_at=COALESCE(send_used_at, ?)"
            " WHERE ask_id=? AND send_hash IS NOT NULL",
            (now, int(approval[4:])),
        )
    else:
        conn.execute(
            "UPDATE engine_approval SET used_at=COALESCE(used_at, ?) WHERE approval_id=?", (now, approval)
        )


def turn_send_off(c, person: str, scope: str, reason: str) -> None:
    """Fail closed (design 5.4): access.messages.send = false at once, as an applied settings change
    by the guard (his tap turns it back on, the normal settings card)."""
    from agent_harbor.awareness import settings as S

    conn = _conn(c)
    sc = settings_scope(person, scope)
    now = _now_iso()
    cur = conn.execute(
        "SELECT value, version FROM setting WHERE person=? AND scope=? AND key='access.messages.send'",
        (person, sc),
    ).fetchone()
    row = {
        "person": person,
        "scope": sc,
        "key": "access.messages.send",
        "old_value": cur[0] if cur else None,
        "new_value": "false",
        "requested_by": GUARD_ACTOR,
        "created_at": now,
    }
    cid = conn.execute(
        "INSERT INTO setting_change (person, scope, key, old_value, new_value, payload_sha256, status,"
        " requested_by, origin, decided_by, decided_at, created_at) VALUES (?,?,?,?,?,?,'applied',?,?,?,?,?)",
        (
            person,
            sc,
            "access.messages.send",
            row["old_value"],
            "false",
            S.payload_hash(row),
            GUARD_ACTOR,
            "guard",
            GUARD_ACTOR,
            now,
            now,
        ),
    ).lastrowid
    conn.execute(
        "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
        " VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT (person, scope, key) DO UPDATE SET value=excluded.value, version=excluded.version,"
        " change_id=excluded.change_id, updated_at=excluded.updated_at",
        (person, sc, "access.messages.send", "false", (int(cur[1]) + 1) if cur else 1, int(cid), now),
    )
    S.invalidate()
    n = revoke_unused(conn, reason, person=person, scope=sc)
    log.warning(
        "access.messages.send turned off for %s/%s: %s (%d unused approvals revoked)", person, sc, reason, n
    )


CANCEL_KIND = "text_card_cancelled"  # outbound kind: the gateway then strips that card's buttons


def _tell_cancelled(conn, task_id, now: str, reason: str) -> None:
    """Review r2b minor 2: one Pilot line in the task's topic when texting-off cancels a card. Its
    outbound kind makes the gateway, once it is delivered, edit the cancelled card so its buttons
    go (gateway.ask_topic.strip_cancelled). DB only (Rule 1); best effort."""
    from agent_harbor.agents import pilot_says

    try:
        r = conn.execute(
            "SELECT c.chat_id, c.message_thread_id, c.conversation_id FROM task t"
            " JOIN conversation c ON c.conversation_id = t.conversation_id WHERE t.task_id=?",
            (task_id,),
        ).fetchone()
        if r is None:
            return
        conn.execute(
            "INSERT INTO outbound_message (chat_id, message_thread_id, text, conversation_id, task_id,"
            " kind, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                r[0],
                r[1] or None,
                pilot_says(f"Text card cancelled, nothing was sent: {reason}."),
                r[2],
                task_id,
                CANCEL_KIND,
                now,
            ),
        )
    except sqlite3.Error:
        log.warning("cancel note for task %s not queued", task_id)


def revoke_unused(
    c, reason: str, *, person: str | None = None, scope: str | None = None, now: str | None = None
) -> int:
    """Review r2 should-fix 3: texting off means no text he already approved can still go out.
    harbor-mac reads only the approval view, so a switch or setting is not enough: every unused
    text approval (of `person`, or all; with `scope`, only the cards whose settings scope is that
    scope's, review r2b minor 3) is marked used, and every pending text card is cancelled with its
    parked task, with one line in its topic (minor 2). Returns how many approvals or cards were
    revoked. DB only (Rule 1)."""
    from agent_harbor.ask import PARKED_STATUS

    conn = _conn(c)
    now = now or _now_iso()
    try:
        rows = conn.execute(
            "SELECT ask_id, task_id, status, scope FROM ask_request WHERE send_action=?"
            " AND send_used_at IS NULL AND status IN ('pending','answered','resumed')",
            (ACTION,),
        ).fetchall()
    except sqlite3.Error:
        return 0
    n = 0
    for ask_id, task_id, status, row_scope in rows:
        owner = resolve_person(conn, row_scope)
        if person is not None and owner != person:
            continue
        if scope is not None and settings_scope(owner, row_scope) != settings_scope(owner, scope):
            continue
        conn.execute(
            "UPDATE ask_request SET send_used_at=COALESCE(send_used_at, ?) WHERE ask_id=?", (now, ask_id)
        )
        if status == "pending":
            conn.execute(
                "UPDATE ask_request SET status='cancelled' WHERE ask_id=? AND status='pending'", (ask_id,)
            )
            conn.execute(
                "UPDATE task SET status='cancelled', error=?, updated_at=? WHERE task_id=? AND status=?",
                ("texting turned off", now, task_id, PARKED_STATUS),
            )
            _tell_cancelled(conn, task_id, now, reason)
        n += 1
    try:  # an engine-path text approval, if one ever exists (none today: all of them, fail closed)
        n += conn.execute(
            "UPDATE engine_approval SET used_at=? WHERE action=? AND used_at IS NULL", (now, ACTION)
        ).rowcount
    except sqlite3.Error:
        pass
    if n:
        log.warning("%d unused text approvals revoked: %s", n, reason)
    return n


def _any_send_on(c, scope: str) -> bool:
    person = resolve_person(c, scope)
    return _setting(c, person, scope, "access.messages.send") is True


def guard_tick(co, now=None) -> None:
    """Coordinator hook `messages_send_guard` (every 60 s, no switch on purpose): while the
    `messages_send` switch or the engine-connectors.json hard off is off, or access.messages.send
    is off for the card's scope, no unused text approval survives (review r2 should-fix 3)."""
    db = co.db
    conn = _conn(db)
    try:
        rows = conn.execute(
            "SELECT DISTINCT scope FROM ask_request WHERE send_action=? AND send_used_at IS NULL"
            " AND status IN ('pending','answered','resumed')",
            (ACTION,),
        ).fetchall()
    except sqlite3.Error:
        return
    if not rows:
        return
    off = off_reason()
    with db.tx() as c:
        if off:
            revoke_unused(c, off)
            return
        for (scope,) in rows:
            if not _any_send_on(c, scope):
                revoke_unused(c, "access.messages.send is off", person=resolve_person(c, scope), scope=scope)


def _wrong_chat_incident(db, approval: str, rep: SendReport) -> None:
    from agent_harbor import incidents

    if not hasattr(db, "tx"):
        return  # a bare connection (tests of the pure path): the setting is off, the line says it
    where = rep.check.name or rep.check.handle or rep.check.chat_guid or "another chat"
    incidents.record_event(
        db,
        incidents.harbor_event(
            INCIDENT_SERVICE,
            "failing",
            "critical",
            "Agent Harbor: a text went to the wrong person",
            f"The approved text ({approval}) was seen in {where}, not in the approved chat. Sending texts "
            "is turned off (access.messages.send). Unsend it on your iPhone if you can.",
            f"{INCIDENT_SERVICE}:wrong_chat:{approval}",
        ),
    )


def verdict(c, person: str, scope: str, approval: str, p: dict, rep: SendReport) -> tuple[str, dict]:
    """(the line for him, ledger data) for one report; applies the guard on a wrong chat."""
    out = outcome(rep)
    t = _card_of(c, approval)
    who = _who(t, p)
    data = {
        "outcome": out,
        "counted": 1 if out in COUNTED else 0,
        "approval": approval,
        "helper_code": rep.helper_code,
        "error": rep.error,
        "check": rep.check.state,
    }
    if out == "sent":
        data["guid"] = rep.check.guid
        return f"Sent to {who} {_hm(rep.check.at)}.", data
    if out == "wrong_chat":
        where = (
            rep.check.name
            or MC.pretty_handle(rep.check.handle or "")
            or rep.check.chat_guid
            or "another chat"
        )
        turn_send_off(c, person, scope, f"wrong chat for {approval}")
        _wrong_chat_incident(c, approval, rep)
        data["wrong"] = {"chat_guid": rep.check.chat_guid, "handle": rep.check.handle}
        return (
            f"The text to {who} showed up in a different chat ({where}). I turned sending texts off "
            "(access.messages.send) until you turn it back on. Unsend it on your iPhone if you can."
        ), data
    if out == "outcome_unknown":
        return (
            f"I could not confirm the text to {who} arrived (not seen in Messages within 30 s). It may "
            "have gone out; I will not retry it. Check Messages on your iPhone."
        ), data
    if out == "needs_setup":
        data["needs_setup"] = True
        return (
            f"Not sent to {who}: texting needs the Messages helper update and grant (harbor-mac 1.6, "
            "the morning setup session). Nothing went out."
        ), data
    if out == "service_unavailable":
        return f"Not sent to {who}: no {p.get('service')} account is on in Messages on the mini.", data
    if out == "not_sent":
        if rep.error == "service_mismatch":
            return (
                f"Not sent to {who}: Messages would have used a different service than the one you "
                f"approved ({p.get('service')}). Nothing went out."
            ), data
        return f"Not sent to {who}: the Messages helper failed before sending. Nothing went out.", data
    if out == "script_failed":
        return (
            f"The Messages helper failed while sending to {who}, so I can't tell whether it went out. "
            "Check Messages on your iPhone."
        ), data
    if out == "refused":
        return f"Not sent to {who}: the Messages helper refused it before sending ({rep.error or out}).", data
    return f"Not sent to {who}: {rep.error or out}.", data


# ---- task 0143: one re-approval card for a send that failed --------------------------------------


def report_outcome(c, approval: str) -> str | None:
    """The recorded outcome of the send that used this approval (its `report` ledger row)."""
    key = hashlib.sha256(f"{OP}:report:{approval}".encode()).hexdigest()
    try:
        r = _conn(c).execute("SELECT result FROM engine_action WHERE idempotency_key=?", (key,)).fetchone()
        return (json.loads(r[0] or "{}").get("data") or {}).get("outcome") if r else None
    except (sqlite3.Error, ValueError):
        return None


def resend_info(c, resend_of: str, msg: dict) -> dict | None:
    """{"of", "outcome"} when `resend_of` names a text card for exactly this text and recipient
    (same helper hash) whose send failed with an outcome that gets a re-approval card; else None.
    Checked by the coordinator at park time, so the card's "not sent" line is never model text."""
    if not isinstance(resend_of, str) or not re.fullmatch(r"ask-[0-9]{1,12}", resend_of):
        return None
    t = _card_of(c, resend_of)
    if t is None or MC.send_hash(t) != MC.send_hash(msg):
        return None
    out = report_outcome(c, resend_of)
    if out not in REAPPROVE:
        return None
    # 0143e: single use, for the coordinator's own card (post_reapproval) and a model-proposed one
    # alike: no second re-send card of the same failed approval (pending or answered), and none
    # once a later send of the same text to the same person went out
    conn = _conn(c)
    try:
        if conn.execute(
            "SELECT 1 FROM ask_request WHERE json_extract(action, '$.resend.of')=? LIMIT 1", (resend_of,)
        ).fetchone():
            return None
        h = MC.send_hash(msg)
        for (later,) in conn.execute(
            "SELECT ask_id FROM ask_request WHERE send_hash=? AND ask_id>? ORDER BY ask_id",
            (h, int(resend_of[4:])),
        ).fetchall():
            if report_outcome(c, f"ask-{later}") in ("sent", "wrong_chat", "outcome_unknown"):
                return None
    except (sqlite3.Error, ValueError):
        return None  # fail closed: no "not sent" line
    return {"of": resend_of, "outcome": out}


def _was_resend(c, approval: str) -> bool:
    if not approval.startswith("ask-"):
        return False
    r = _conn(c).execute("SELECT action FROM ask_request WHERE ask_id=?", (int(approval[4:]),)).fetchone()
    try:
        return bool(r and r[0] and isinstance(json.loads(r[0]).get("resend"), dict))
    except ValueError:
        return False


def reapprove_line(c, approval: str, out: str) -> tuple[str, bool]:
    """(the sentence the result text gets, whether to post the card). Inside the report's
    transaction; the card itself is posted after COMMIT (post_reapproval), when the report row with
    its outcome exists for AskDesk.park to check (resend_info).

    No spam: a card is posted once per failed approval (the report row is written once), and never
    for a failed re-send card (the second identical failure means the helper needs fixing first; the
    text stays readable through `outbound_list` and Shelly offers it again after the fix)."""
    if out not in REAPPROVE:
        return "", False
    if _was_resend(c, approval):
        return (
            " It failed again after you tapped Send on the new card, so I did not post another one; "
            "the text is kept and I will offer it again once the helper is fixed.",
            False,
        )
    if out == "needs_setup":
        return " The same text is waiting on a new card; tap Send once the Messages helper is set up.", True
    if out in MAYBE_SENT:
        return " If it did not arrive, tap Send on the new card to send the same text.", True
    return " Tap Send on the new card to send the same text again, or Drop.", True


def post_reapproval(co, person: str, scope: str, approval: str, p: dict, caller: str) -> int | None:
    """ONE new [Send] [Drop] card with the exact same text and recipient, on a fresh task
    (messages.reply_card), so one tap sends it through the normal approval path: a new approval,
    every check again; the failed approval stays used. Returns the card's task id or None."""
    t = _card_of(co.db.conn, approval) or {}
    if approval.startswith("ask-") and (not t or resend_info(co.db.conn, approval, t) is None):
        # 0143e: the same single-use rule as a model-proposed re-send (resend_info)
        log.info("re-approval card for %s not posted: already re-offered or sent since", approval)
        return None
    from agent_harbor import messages as M

    res = M.reply_card(
        co,
        person,
        scope,
        to=t.get("to") or p.get("to") or "",
        chat=t.get("chat") or p.get("chat") or "",
        body=p.get("body") or "",
        chat_ref="resend",
        caller=caller,
        origin=f"re-send of {approval}",
        resend_of=approval,
    )
    if not res.ok:
        log.warning("re-approval card for %s not posted: %s", approval, res.text)
        return None
    co.db.audit(
        "coordinator", "text_send.reapproval", "ok", entity=f"text:{approval}",
        metadata={"task": (res.data or {}).get("task_id")},
    )
    return (res.data or {}).get("task_id")


def _ledger_payload(p: dict, approval: str, phase: str) -> dict:
    return {
        "phase": phase,
        "approval": approval,
        "recipient": recipient(p),
        "service": p.get("service"),
        "body_sha256": body_sha(p.get("body") or ""),
        "body_chars": len(p.get("body") or ""),
    }


def post_send_check(
    c,
    person: str,
    scope: str,
    approval_id: str,
    *,
    payload: dict | None = None,
    report=None,
    owner_user_id=None,
    caller: str = "shelly",
    origin: str = "triage",
    task_id=None,
) -> Result:
    """The wrong-recipient guard (5.4) for a send the worker reported: the right chat = done; another
    chat = incident and access.messages.send off at once; not seen = outcome_unknown (no retry);
    exit 3 = needs_setup. Writes one ledger row (engine_action type text_send, phase report) once per
    approval and burns the approval. `c` is the coordinator Database (or a connection)."""
    _need(person, scope)
    if payload is None or report is None:
        return Result(
            False, "post_send_check needs the sent payload and the worker's report", {"error": "usage"}
        )
    rep = report if isinstance(report, SendReport) else SendReport.model_validate(report)
    p = HM.messages_payload(**{k: payload.get(k, "") for k in ("to", "chat", "service", "body")})
    row = (
        _conn(c)
        .execute("SELECT action, payload_hash FROM harbor_mac_approval WHERE approval_id=?", (approval_id,))
        .fetchone()
    )
    if row is None or row[0] != ACTION or row[1] != HM.payload_hash(p):
        return Result(False, "the report does not match an approved text", {"error": "refused"})
    sc = settings_scope(person, scope)
    key = hashlib.sha256(f"{OP}:report:{approval_id}".encode()).hexdigest()
    prev = _conn(c).execute("SELECT result FROM engine_action WHERE idempotency_key=?", (key,)).fetchone()
    if prev is not None:
        r = json.loads(prev[0] or "{}")
        return Result(True, r.get("text", "Recorded."), r.get("data") or {})

    def apply(conn_or_db):
        now = _now_iso()
        text, data = verdict(conn_or_db, person, scope, approval_id, p, rep)
        _burn(conn_or_db, approval_id, now)
        body = json.dumps(_ledger_payload(p, approval_id, "report"), sort_keys=True)
        _conn(conn_or_db).execute(
            "INSERT INTO engine_action (caller, scope, owner, origin, type, payload, payload_hash,"
            " idempotency_key, decision, state, external_id, result, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,'tell',?,?,?,?,?)",
            (
                caller,
                sc,
                person,
                origin,
                OP,
                body,
                hashlib.sha256(body.encode()).hexdigest(),
                key,
                "outcome_unknown" if data["outcome"] == "outcome_unknown" else "done",
                data.get("guid"),
                json.dumps({"text": text, "data": data, "task": task_id}, sort_keys=True),
                now,
                now,
            ),
        )
        return text, data

    if hasattr(c, "tx"):
        with c.tx():
            text, data = apply(c)
    else:
        text, data = apply(c)
    return Result(data["outcome"] == "sent", text, data)


# ---- engine op (coordinator: EngineDesk.call) --------------------------------------------------------


class TextSendArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    phase: Literal["propose", "check", "report"] = Field(
        default="propose",
        description="propose: check a card (harbor-messages propose); check, report: harbor-messages send.",
    )
    to: str = Field(default="", max_length=254, description="E.164 number (+15125550100) or email address.")
    chat: str = Field(default="", max_length=200, description="A group chat guid (instead of to).")
    service: str = Field(default="", max_length=10, description="iMessage (default), SMS or RCS.")
    body: str = Field(default="", max_length=4000, description="The exact text, 1-1,000 characters.")
    name: str | None = Field(default=None, max_length=200, description="Contact name (from harbor-messages).")
    match: Literal["contact", "own", "typed", "group"] | None = None
    participants: list[str] = Field(default_factory=list, max_length=MC.MAX_PARTICIPANTS)
    approval: str | None = Field(
        default=None, max_length=64, pattern=r"^(ask-[0-9]{1,12}|[A-Za-z0-9_-]{1,64})$"
    )
    report: SendReport | None = Field(default=None, description="Filled by harbor-messages send only.")


ARGS: dict = {"text_send": TextSendArgs}


def _refused(text: str):
    from agent_harbor.engine.act import Refused

    return Refused(text)


def _payload_of(person: str, scope: str, a: TextSendArgs) -> dict:
    try:
        return payload(person, scope, to=a.to, chat=a.chat, body=a.body, service=a.service)
    except HM.PayloadError as e:
        if e.error == "recipient_short_code":
            raise _refused("short codes are never texted") from None
        raise _refused(str(e)) from None


def engine_op(desk, ctx, op: str, a: TextSendArgs):
    """text_send: propose (a checked card), check (right before the helper), report (after it)."""
    if op != OP:
        raise _refused(f"{op} is not a text operation")
    db = desk.db
    person = resolve_person(db.conn, ctx.scope)
    owner_id = int(getattr(desk.cfg, "authorized_user_id", 0) or 0) or None
    if a.phase == "propose":
        obj = {k: v for k, v in a.model_dump(include=set(MC.FIELDS)).items() if v not in (None, "", [])}
        t, why = check_proposal(db.conn, person, ctx.scope, obj)
        if t is None:
            raise _refused(why or "not allowed")
        h = MC.send_hash(t)
        body = ask_body(t, caller=ctx.caller, scope=ctx.scope)

        def run_propose():
            return (
                "Checked. Post the card (harbor-messages does); nothing is sent until Owner taps Send.",
                {"message": t, "payload_hash": h, "ask": body},
                None,
                f"text:{recipient(t)[:80]}",
            )

        p = HM.messages_payload(
            to=t.get("to", ""), chat=t.get("chat", ""), service=t["service"], body=t["body"]
        )
        return {"payload": _ledger_payload(p, "", "propose"), "decision": "silent", "run": run_propose}
    if not a.approval:
        raise _refused("sending a text always needs Owner's tap on the card first (no approval given)")
    if a.phase == "check" and not (a.to or a.chat or a.body):
        # review r2 should-fix 8: `harbor-messages send --approval ask-<n>` alone. The text comes from
        # the approved card itself, so no model ever copies the body (quotes, $, emoji, new lines).
        t = _card_of(db.conn, a.approval)
        if t is None:
            raise _refused("Not sent: no approved text card with that id")
        p = _payload_of(
            person,
            ctx.scope,
            TextSendArgs(
                to=t.get("to") or "",
                chat=t.get("chat") or "",
                service=t.get("service") or "",
                body=t.get("body") or "",
            ),
        )
    else:
        p = _payload_of(person, ctx.scope, a)
    if a.phase == "check":
        why = check_send(db.conn, person, ctx.scope, a.approval, p, owner_user_id=owner_id) or task_reason(
            db.conn, a.approval, ctx.task_id
        )
        if why:
            raise _refused(f"Not sent: {why}")

        def run_check():
            # one check per approval (review r2 should-fix 7): the coordinator itself refuses a
            # replay, not only the helper's ledger. Inside the action's transaction, so two calls
            # at once cannot both pass.
            if already_checked(db.conn, a.approval):
                raise _refused("Not sent: this approval was already used for a send")
            return (
                "Approved text; the helper may send it once.",
                {"ok": True, "payload_hash": HM.payload_hash(p), "input": MC.helper_input(p)},
                None,
                f"text:{a.approval}",
            )

        return {
            "payload": _ledger_payload(p, a.approval, "check"),
            "decision": "silent",
            "run": run_check,
            # review r2b minor 1: the recipient and body go to the helper, never into
            # engine_action.result (the ledger keeps the body's hash and length only)
            "private": ("input",),
        }
    # report
    if a.report is None:
        raise _refused("a report needs the worker's result (harbor-messages send)")
    row = db.one("SELECT action, payload_hash FROM harbor_mac_approval WHERE approval_id=?", (a.approval,))
    if row is None or row["action"] != ACTION or row["payload_hash"] != HM.payload_hash(p):
        raise _refused("the report does not match an approved text")
    why = task_reason(db.conn, a.approval, ctx.task_id)
    if why:
        raise _refused(why)
    rep = a.report

    def run_report():
        text, data = verdict(db, person, ctx.scope, a.approval, p, rep)
        _burn(db.conn, a.approval, _now_iso())
        co = getattr(desk, "co", None)
        # 0143e: a re-approval card only for a report that follows the coordinator's own check
        # of this approval (the helper ran through harbor-messages send); a bare report, e.g. one
        # a model sent through the engine with a made-up failure, records the outcome but never
        # puts "Nothing went out" on a card
        if co is not None and data["outcome"] in REAPPROVE and already_checked(db.conn, a.approval):
            # task 0143: the exact text comes back to him on one [Send] [Drop] card, posted once
            # this report (with its outcome) is committed
            more, post = reapprove_line(db.conn, a.approval, data["outcome"])
            text += more
            data["reapproval_card"] = post
            if post:
                db.after_commit(
                    lambda: post_reapproval(co, person, ctx.scope, a.approval, p, ctx.caller)
                )
        return text, data, None, (f"text:{rep.check.guid}" if rep.check.guid else f"text:{a.approval}")

    return {
        "payload": _ledger_payload(p, a.approval, "report"),
        "decision": "tell",
        "run": run_report,
        "key": hashlib.sha256(f"{OP}:report:{a.approval}".encode()).hexdigest(),
    }
