"""MCP server (stdio) with one tool: ask_owner (the design notes).

Started by each Claude session from the catalog entry tools/ask (`${HARBOR_PYTHON} -I server.py`,
the worker venv's Python, so `agent_harbor.ask` is importable). It never talks to the network or
the coordinator: it checks the question, writes it to the run's ask file (HARBOR_ASK_FILE, set by
the worker only for chat tasks) and tells the model to end its turn. The worker reports the
question with the completion; the coordinator parks the task and posts it on Telegram.

Protocol: newline-delimited JSON-RPC 2.0 on stdin/stdout (initialize, tools/list, tools/call,
ping); logs only on stderr.
"""

from __future__ import annotations

import json
import os
import sys

from agent_harbor.ask import (
    CONTACT_ACTIONS,
    MAIL_ACTION,
    MAIL_HTML_ACTION,
    MAX_OPTION,
    MAX_OPTIONS,
    MAX_QUESTION,
    TOOL_NAME,
    check_contact,
    check_mail,
    check_request,
    contact_action,
    mail_action,
    render_contact,
    render_mail,
)

SERVER_INFO = {"name": "agent-harbor-ask", "version": "1.0.0"}
DEFAULT_PROTOCOL = "2025-06-18"

DESCRIPTION = (
    "Ask Owner (the owner) a question on Telegram, or get his approval for one exact risky action. "
    "Use this ONLY when strictly necessary: a real choice only he can make, information you cannot "
    "find yourself in files, mail, calendar or the conversation, or an action on the risky-actions "
    "list (sending anything to someone else, spending money, deleting what you did not create, "
    "changing other people's events, sharing, logins or account changes, admin or other services "
    "on the mini, jobs outside the limits). If the action is reversible and touches only Owner or "
    "your own objects, decide and do it; do not ask. Never ask for passwords, codes, keys or other "
    "secrets: such questions are refused. One question per task run; prefer 2-4 short options. "
    "Restate the subject in one line; never name an option by a letter or number alone ('Approve B?', "
    "option 'A'): each option says what it is. For a plan with several items, make each item "
    "changeable on its own and give your recommended default for each. "
    "After this tool returns, the task is PARKED: end your turn immediately with one short line, do "
    "no more work. You will be resumed in this same session with his answer. "
    "EMAIL: to send an email, pass kind 'approval' and the `mail` field with the exact message "
    "(to, cc, bcc, subject, body, from, format). Owner sees From, To, Cc, Subject and the full body and "
    "taps Approve; when you are resumed you get the approval id 'ask-<n>' and the exact command and JSON "
    "to send (`harbor-mail send-html --approval ask-<n> --input -` for format 'html', "
    "`harbor-mail send --approval ask-<n> --input -` for plain text). The "
    "approval works once, for that exact message only. Use format 'html' by default for any email with "
    "structure (lists, a table, headings, links, emphasis): write the body in simple Markdown, it is "
    "sent formatted from owner@icloud.example (leave from empty). Plain text (format 'text') when he "
    "wants it from his personal or work account, or for a short personal note. "
    "CONTACTS: to add or edit one of Owner's contacts, pass kind 'approval' and the `contact` field: "
    "{\"op\": \"add\", \"contact\": {fields}} or {\"op\": \"update\", \"id\": ..., \"before\": <contact from "
    "harbor-contacts-edit get, unchanged>, \"changes\": {only the fields to change}}. Owner sees the "
    "exact change (old -> new for an edit); when resumed you get the approval id and the exact command. "
    "Contacts are never deleted."
)

INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "question": {
            "type": "string",
            "description": f"The question, short and self-contained (max {MAX_QUESTION}).",
        },
        "options": {
            "type": "array",
            "items": {"type": "string", "maxLength": MAX_OPTION},
            "maxItems": MAX_OPTIONS,
            "description": "Button labels Owner can tap (kind 'question').",
        },
        "allow_free_text": {
            "type": "boolean",
            "description": "Whether he may answer with text instead of a button (default true).",
        },
        "kind": {
            "type": "string",
            "enum": ["question", "approval"],
            "description": "'approval': Approve/Reject of the exact action below; bound to it, usable once.",
        },
        "why": {"type": "string", "description": "One line: why you cannot decide this yourself."},
        "mail": {
            "type": "object",
            "description": (
                "For an email (kind 'approval'): the exact message. from defaults to "
                "owner@example.com; use owner@work.example only for work when Owner asks."
            ),
            "properties": {
                "to": {"type": "array", "items": {"type": "string"}},
                "cc": {"type": "array", "items": {"type": "string"}},
                "bcc": {"type": "array", "items": {"type": "string"}},
                "subject": {"type": "string"},
                "body": {
                    "type": "string",
                    "description": (
                        "Full body exactly as approved: plain text, or simple Markdown when format is "
                        "'html' (# headings, **bold**, *italics*, - or 1. lists, [text](https://...) "
                        "links, | tables |, > quotes). No raw HTML (it is shown as text)."
                    ),
                },
                "from": {"type": "string"},
                "format": {
                    "type": "string",
                    "enum": ["html", "text"],
                    "description": (
                        "'html': formatted email from the Markdown body, sent through iCloud as "
                        "owner@icloud.example (default for structured emails). 'text' (or absent): "
                        "plain text through Mail, from owner@example.com or owner@work.example."
                    ),
                },
            },
            "required": ["to", "subject", "body"],
        },
        "contact": {
            "type": "object",
            "description": (
                "For a contact add or edit (kind 'approval'). op 'add' with contact = fields, or op "
                "'update' with id, before (the `contact` object from harbor-contacts-edit get, unchanged) "
                "and changes (only the fields to change). Fields: given_name, family_name, organization, "
                "birthday (YYYY-MM-DD or --MM-DD), emails and phones ([{label, value}]), postal_addresses "
                "([{label, street, city, state, postal_code, country}]); a list replaces the whole list."
            ),
            "properties": {
                "op": {"type": "string", "enum": ["add", "update"]},
                "contact": {"type": "object"},
                "id": {"type": "string"},
                "before": {"type": "object"},
                "changes": {"type": "object"},
            },
            "required": ["op"],
        },
        "tracker_items": {
            "type": "array",
            "items": {"type": "integer"},
            "maxItems": 5,
            "description": (
                "For kind 'approval': the numbers of the tracked actions (action tracker items waiting for "
                "his OK) this approval is for. Their titles are shown on the card; his answer moves only "
                "these (approve: in progress, reject: rejected). Leave out when none."
            ),
        },
        "action": {
            "type": "object",
            "description": "For kind 'approval': the exact action. A changed action needs a new approval.",
            "properties": {
                "tool": {"type": "string", "description": "Tool that will run it, e.g. Bash."},
                "text": {"type": "string", "description": "The exact command, message or payload."},
                "summary": {"type": "string", "description": "One line in plain words."},
            },
            "required": ["text"],
        },
    },
    "required": ["question"],
}


def _result(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def ask(args: dict) -> dict:
    path = os.environ.get("HARBOR_ASK_FILE", "")
    if not path:
        return _result(
            "Ask is not available in this kind of session (only chat tasks can be parked). Decide "
            "yourself if it is safe and reversible; otherwise stop and state the open question in "
            "your reply.",
            True,
        )
    question = str(args.get("question") or "").strip()
    options = args.get("options") or []
    if isinstance(options, list):
        options = [str(o).strip() for o in options]
    free_text = args.get("allow_free_text") is not False
    kind = str(args.get("kind") or "question")
    action = args.get("action") if isinstance(args.get("action"), dict) else None
    mail = None
    contact = None
    if args.get("mail") is not None:
        # task 0065: an email. The approval binds to this exact message (to, cc, bcc, subject,
        # body, from); the coordinator re-checks it and renders what the owner sees from it.
        kind = "approval"
        mail, why_not = check_mail(args.get("mail"))
        if mail is None:
            return _result(f"Not sent: {why_not}.", True)
        summary = str((action or {}).get("summary") or "")[:300] or f"Send an email: {mail['subject']}"[:300]
        action = {"tool": mail_action(mail), "text": render_mail(mail), "summary": summary}
    elif args.get("contact") is not None:
        # task 0067: a contact add/edit. The approval binds to this exact change; the coordinator
        # re-checks it and renders the card (old -> new per field for an edit) from it.
        kind = "approval"
        contact, why_not = check_contact(args.get("contact"))
        if contact is None:
            return _result(f"Not sent: {why_not}.", True)
        default = "Add a contact" if contact["op"] == "add" else "Edit a contact"
        summary = str((action or {}).get("summary") or "")[:300] or default
        action = {"tool": contact_action(contact), "text": render_contact(contact), "summary": summary}
    elif isinstance(action, dict) and str(action.get("tool") or "").strip() in CONTACT_ACTIONS:
        return _result(
            "Not sent: to approve a contact change, pass the `contact` field (op add or update) with the "
            "exact change, not action.text.",
            True,
        )
    elif isinstance(action, dict) and str(action.get("tool") or "").strip() in (
        MAIL_ACTION,
        MAIL_HTML_ACTION,
    ):
        return _result(
            "Not sent: to approve an email, pass the `mail` field (to, cc, bcc, subject, body, from) "
            "with the exact message, not action.text.",
            True,
        )
    if kind == "approval":
        free_text = False
    reason = check_request(question, options, free_text, kind, action)
    if reason is not None:
        return _result(f"Not sent: {reason}.", True)
    if os.path.exists(path):
        return _result("You already asked in this run; only one question per run. End your turn now.", True)
    body = {
        "question": question,
        "options": options if kind == "question" else [],
        "allow_free_text": free_text,
        "kind": kind,
        "why": str(args.get("why") or "")[:300] or None,
        "action": action,
    }
    items = args.get("tracker_items")
    if items:
        if kind != "approval" or not isinstance(items, list) or len(items) > 5 or not all(
            isinstance(i, int) and not isinstance(i, bool) for i in items
        ):
            return _result(
                "Not sent: tracker_items is a list of up to 5 action numbers, on an approval only.", True
            )
        body["tracker_items"] = items
    if mail is not None:
        body["mail"] = mail
    if contact is not None:
        body["contact"] = contact
    tmp = path + ".tmp%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(body, ensure_ascii=False).encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return _result(
        "Question sent to Owner. The task is now parked: end your turn immediately with one short "
        "line (for example 'Waiting for Owner's answer.'). Do not do any more work. You will be "
        "resumed in this same session with his answer."
    )


def handle(msg: dict) -> dict | None:
    method = msg.get("method")
    mid = msg.get("id")
    if mid is None:  # a notification (e.g. notifications/initialized): no reply
        return None
    if method == "initialize":
        proto = (msg.get("params") or {}).get("protocolVersion") or DEFAULT_PROTOCOL
        res = {"protocolVersion": proto, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": [{"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA}]}
    elif method == "tools/call":
        p = msg.get("params") or {}
        if p.get("name") != TOOL_NAME:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        try:
            res = ask(p.get("arguments") or {})
        except Exception as e:  # noqa: BLE001 - reported to the model, never a crash
            res = _result(f"Not sent: internal error ({type(e).__name__}).", True)
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        out = handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
