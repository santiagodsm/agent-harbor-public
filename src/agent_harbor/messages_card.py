"""The text approval card: [Send] [Edit] [No] (the design notes, 5.3; handoff
2026-10-29 section 3 decision 3; task 0109 M4).

A text to approve travels as the `message` field of an Ask approval (like `mail` for email, task
0065): {"to" | "chat", "service", "body", "name", "match", "participants"}. The coordinator
(`messages_send.check_proposal`, called from `ask.AskDesk.park`) re-checks it and returns the
canonical object; this module renders the card from that object only (never from model text),
gives the buttons and the resume prompt, and builds the new card for [Edit].

- The approval binds `ask_request.send_hash` = harbor-mac's own `messages.send` payload hash
  (harbor_mac.messages_hash: {action, to, chat, service, body}), so `harbor-mac messages send
  --approval ask-<n>` accepts exactly this text, once. The question's payload hash covers the
  whole object (name, match, participants too), so the card he saw is the card he answered.
- Contact names, group names and participants are T3 data: shown inside the fence, quoted.
- A typed number (not in Contacts) is allowed with a warning line (decision 3); short codes never.
- [Send] = approve, [No] = reject, [Edit] = "reply to this card with the new text": the reply
  becomes a new card for the same recipient and service (new payload, new hash); nothing is sent.

Standard library only (ask.py imports it at module level; the MCP server imports ask.py).
"""

from __future__ import annotations

import json
import re

from agent_harbor import harbor_mac as HM

ACTION = HM.MESSAGES_SEND  # 'messages.send'
KEY = "message"  # the key of the text object in ask_request.action (and in the Ask report)
TOOL_CMD = "harbor-messages"
MATCHES = ("contact", "own", "typed", "group")
FIELDS = ("to", "chat", "service", "body", "name", "match", "participants")
MAX_NAME = 100
MAX_PARTICIPANTS = 20
MAX_BODY = HM.MAX_TEXT_BODY  # 1,000: [Edit] checks his raw text against it
EDIT_PREFIX = "edit: "
# the prompt of the chat task messages.reply_card creates (code text; the session never writes it)
REPLY_TASK_PREFIX = "Texts reply card for text chat #"
SEND_LABEL, EDIT_LABEL, NO_LABEL = "Send", "Edit", "No"
DROP_LABEL = "Drop"  # task 0143: the re-approval card after a failed send: [Send] [Drop]
_CTRL = re.compile("[\x00-\x1f\x7f  ​-‏‪-‮⁦-⁩﻿]")


def send_hash(t: dict) -> str:
    """harbor-mac's hash of exactly what the helper will send (parity: harbor_mac.py, H1)."""
    return HM.messages_hash(
        to=t.get("to") or "", chat=t.get("chat") or "", service=t["service"], body=t["body"]
    )


def helper_input(t: dict) -> dict:
    """The JSON `harbor-messages send` (and `harbor-mac messages send`) takes on stdin."""
    out = {"service": t["service"], "body": t["body"]}
    if t.get("chat"):
        out["chat"] = t["chat"]
    else:
        out["to"] = t["to"]
    return out


def clean_name(v) -> str | None:
    """A display name (T3 data): one line, no control or invisible characters, at most 100."""
    if not isinstance(v, str):
        return None
    s = _CTRL.sub("", " ".join(v.split()))[:MAX_NAME]
    return s or None


def pretty_handle(h: str) -> str:
    """+15125550100 -> '+1 512 555 0100' (US numbers); anything else as it is."""
    if re.fullmatch(r"\+1\d{10}", h or ""):
        return f"+1 {h[2:5]} {h[5:8]} {h[8:]}"
    return h or ""


def warning_line(t: dict) -> str | None:
    if t.get("match") == "typed":
        return (
            f"Warning: {pretty_handle(t.get('to') or '')} is not in your Contacts (a typed number or "
            "address). Check it before you tap Send."
        )
    return None


def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def render(t: dict) -> str:
    """What the card shows (and ask_request.action.text holds): recipient, service, the full body."""
    if t.get("chat"):
        who = ", ".join(json.dumps(p, ensure_ascii=False) for p in t.get("participants") or []) or "?"
        name = f' "{t["name"]}"' if t.get("name") else ""
        head = [f"To the group{name}: {t['chat']}", f"Everyone in it gets it: {who}"]
    else:
        if t.get("match") == "typed":
            src = "typed, not in your Contacts"
        elif t.get("match") == "own":
            src = "your own"
        else:
            src = "from your Contacts"
        name = f'"{t["name"]}" ' if t.get("name") else ""
        head = [f"To: {name}{pretty_handle(t['to'])} ({src})"]
    head.append(f"Service: {t['service']}")
    return "\n".join(head) + "\n\n" + t["body"]


def action_of(row) -> dict | None:
    if row["kind"] != "approval" or not row["action"]:
        return None
    try:
        a = json.loads(row["action"])
    except ValueError:
        return None
    return a if isinstance(a, dict) and isinstance(a.get(KEY), dict) else None


def is_text_card(row) -> bool:
    return action_of(row) is not None


def is_resend(row) -> bool:
    """Task 0143: a re-approval card after a send that did not go out (checked at park time)."""
    a = action_of(row)
    return a is not None and isinstance(a.get("resend"), dict)


# the first line of a re-approval card, by the failed send's outcome (coordinator words only)
RESEND_HEAD = {
    "not_sent": "Not sent: the Messages helper failed before sending. Nothing went out.",
    "service_unavailable": "Not sent: that Messages service was not available. Nothing went out.",
    "needs_setup": "Not sent: the Messages helper needs its setup first. Nothing went out.",
    "script_failed": (
        "The Messages helper failed while sending this, so it may or may not have gone out. Check "
        "Messages on your iPhone before you tap Send."
    ),
}


def is_reply_task(task) -> bool:
    """A task messages.reply_card made only to hold a triage or /texts reply card: [No] closes it
    in the coordinator, with no model session (review r2 minor)."""
    if task is None or task["kind"] != "chat":
        return False
    return str(task["prompt"] or "").startswith(REPLY_TASK_PREFIX)


def card_text(row, a: dict, label: str) -> str:
    """The card (mail-card layout, task 0065 review fix 3): the real text first, rendered from the
    hashed object in escaped <pre>; the warning line outside the fence; the agent's own words last,
    labelled and fenced, so nothing she writes can pose as the text itself."""
    t = a[KEY]
    rs = a.get("resend") if isinstance(a.get("resend"), dict) else None
    if rs is not None:  # task 0143: plain words, the exact text and recipient, [Send] [Drop]
        head = RESEND_HEAD.get(str(rs.get("outcome")), RESEND_HEAD["not_sent"])
        parts = [f"{head} The same text, to the same person:", _fence(render(t))]
        w = warning_line(t)
        if w:
            parts.append(w)
        parts.append("Tap Send to send it now (once, exactly as shown), or Drop.")
        return "\n\n".join(parts)
    parts = [
        f"{label} wants to send this text. It goes out exactly as shown, once, only if you tap Send:",
        _fence(render(t)),
    ]
    w = warning_line(t)
    if w:
        parts.append(w)
    note = [row["question"]]
    if row["why"]:
        note.append(f"Why: {row['why']}")
    if a.get("summary"):
        note.append(f"Summary: {a['summary']}")
    parts += [
        f"{label}'s note:",
        _fence("\n".join(note)),
        "Tap Send, No, or Edit (then reply to this message with the new text). Never send passwords "
        "or codes here.",
    ]
    return "\n\n".join(parts)


def first_row(aid: int, ph: str, cb, resend: bool = False) -> list[dict]:
    if resend:  # task 0143: [Send] [Drop] (Drop = No: nothing is sent, the card closes)
        return [
            {"text": SEND_LABEL, "callback_data": cb(aid, "a", ph)},
            {"text": DROP_LABEL, "callback_data": cb(aid, "r", ph)},
        ]
    return [
        {"text": SEND_LABEL, "callback_data": cb(aid, "a", ph)},
        {"text": EDIT_LABEL, "callback_data": cb(aid, "c", ph)},
        {"text": NO_LABEL, "callback_data": cb(aid, "r", ph)},
    ]


def send_command(approval_id: str) -> str:
    return f"{TOOL_CMD} send --approval {approval_id}"


def resume_text(row, a: dict, approval_id: str) -> str:
    """Review r2 should-fix 8: the resume carries only the approval id. `harbor-messages send`
    fetches the approved text from the coordinator, so no session retypes the body."""
    if row["answer_choice"] == "approve":
        return (
            f"He tapped Send for this exact text, once (approval id {approval_id}). Send it now with "
            f"exactly this command, nothing on stdin:\n{send_command(approval_id)}\nIt sends the text "
            "he approved (the coordinator gives it; you never type it) and checks that it arrived in the "
            "right chat. Then tell him in one line what the command printed (sent, or the exact error). "
            "Never send it any other way."
        )
    return "He tapped No. Do not send this text; continue without it or say what you need."


def edited(row, text: str) -> dict | None:
    """The Ask body of the new card after [Edit]: same recipient and service, his new text as the
    body (exactly as he wrote it), the same session. None when the row is not a text card."""
    a = action_of(row)
    if a is None:
        return None
    t = dict(a[KEY])
    t["body"] = text
    t.pop("warning", None)
    return {
        "question": row["question"],
        "kind": "approval",
        "why": row["why"],
        "action": {
            "tool": ACTION,
            "text": "(rendered by the coordinator)",
            "summary": a.get("summary") or "",
        },
        KEY: {k: t.get(k) for k in FIELDS if t.get(k) not in (None, "", [])},
        # the tracked actions named on the old card stay named on the new one (re-checked at park)
        "tracker_items": [
            int(n["id"])
            for n in a.get("tracker") or []
            if isinstance(n, dict) and isinstance(n.get("id"), int)
        ],
        "caller": row["caller"],
        "scope": row["scope"],
        "session_id": row["session_id"],
    }
