"""`outbound_list` (task 0143): the agents' read path to texts and emails they proposed to send.

A text can fail in the Messages helper, and the agent then has no copy of it. The exact text and
recipient were in ask_request.action the whole time, but no tool
showed them to an agent. This read-only engine op lists the recent outbound approval cards of the
caller's scope (texts and emails): who it goes to, the exact text, his answer and what happened
when it was sent (sent, not sent, unknown, waiting for him), so an agent can explain a failure,
offer it again (harbor-messages propose / an email approval with the same text) or answer "what
did that text say?".

Engine op contract (engine/ops.py DELEGATED): AVAILABLE_OPS, ARGS, engine_op(desk, ctx, op, args)
-> (text, data) for a read op. Coordinator-safe: sqlite, pydantic and the standard library only.
Nothing is written; secrets never appear on a card (ask.check_request refuses them).
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AVAILABLE_OPS: frozenset[str] = frozenset({"outbound_list"})
TEXT_ACTION = "messages.send"
MAIL_ACTIONS = ("mail.send", "mail.send_html")


class OutboundList(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["any", "text", "email"] = Field(default="any", description="Texts, emails or both.")
    status: Literal["any", "failed", "waiting", "sent"] = Field(
        default="any",
        description="failed: not sent or unknown; waiting: card not answered yet; sent: confirmed sent.",
    )
    to: str = Field(default="", max_length=200, description="Words in the recipient's name or address.")
    days: int = Field(default=7, ge=1, le=60, description="How far back to look.")
    limit: int = Field(default=10, ge=1, le=30)


ARGS: dict = {"outbound_list": OutboundList}


def _text_outcome(conn, ask_id: int) -> str | None:
    from agent_harbor import messages_send as MS

    return MS.report_outcome(conn, f"ask-{ask_id}")


def _state(row, kind: str, conn) -> str:
    if row["status"] == "pending":
        return "waiting for his answer"
    if row["status"] in ("cancelled", "expired"):
        return row["status"]
    if row["answer_choice"] != "approve":
        return "he said no"
    if kind == "text":
        out = _text_outcome(conn, int(row["ask_id"]))
        if out is None:
            return "approved, not sent yet" if row["send_used_at"] is None else "approved, send not recorded"
        return {
            "sent": "sent",
            "not_sent": "NOT sent (nothing went out)",
            "service_unavailable": "NOT sent (service unavailable)",
            "needs_setup": "NOT sent (helper needs setup)",
            "refused": "NOT sent (helper refused)",
            "script_failed": "UNKNOWN whether sent (helper failed mid-send)",
            "outcome_unknown": "UNKNOWN whether sent (not seen in Messages)",
            "wrong_chat": "went to the WRONG chat",
        }.get(out, f"failed ({out})")
    return "approved and used" if row["send_used_at"] is not None else "approved, not sent yet"


def _matches_status(state: str, want: str) -> bool:
    if want == "any":
        return True
    if want == "waiting":
        return state.startswith("waiting")
    if want == "sent":
        return state in ("sent", "approved and used")
    return state.startswith(("NOT", "UNKNOWN", "failed", "went to")) or "not recorded" in state


def engine_op(desk, ctx, op: str, a: OutboundList):
    """Read op: (text for the agent, data)."""
    db = desk.db
    since = (db.clock() - timedelta(days=a.days)).strftime("%Y-%m-%dT%H:%M:%S")
    # chat cards record the bare scope 'personal' (ask.AskDesk.park default); it is the owner's
    # personal scope, never a family one
    scopes = [ctx.scope] + (["personal"] if str(ctx.scope).startswith("personal:") else [])
    rows = db.query(
        f"SELECT * FROM ask_request WHERE kind='approval' AND scope IN ({','.join('?' * len(scopes))})"
        " AND created_at>=? AND send_action IS NOT NULL ORDER BY ask_id DESC LIMIT 200",
        (*scopes, since),
    )
    items = []
    want_to = a.to.lower()
    for r in rows:
        try:
            act = json.loads(r["action"] or "{}")
        except ValueError:
            continue
        if isinstance(act.get("message"), dict):
            kind, m = "text", act["message"]
            to = f"{m.get('name') or ''} {m.get('to') or m.get('chat') or ''}".strip()
            body = str(m.get("body") or "")
            extra = {"service": m.get("service")}
        elif isinstance(act.get("mail"), dict):
            kind, m = "email", act["mail"]
            to = ", ".join(m.get("to") or [])
            body = str(m.get("body") or "")
            extra = {"subject": m.get("subject"), "cc": m.get("cc") or [], "format": m.get("format")}
        else:
            continue
        if a.kind != "any" and kind != a.kind:
            continue
        if want_to and want_to not in to.lower():
            continue
        state = _state(r, kind, db.conn)
        if not _matches_status(state, a.status):
            continue
        items.append(
            {
                "approval": f"ask-{r['ask_id']}",
                "kind": kind,
                "to": to,
                "body": body,
                "state": state,
                "asked_at": r["created_at"],
                **extra,
            }
        )
        if len(items) >= a.limit:
            break
    if not items:
        return "No matching texts or emails in that window.", {"items": []}
    lines = []
    for it in items:
        head = f"{it['approval']} {it['kind']} to {it['to']} ({it['asked_at'][:16]} UTC): {it['state']}"
        if it.get("subject"):
            head += f"; subject {it['subject']!r}"
        lines.append(head + "\n" + it["body"])
    tail = (
        "\nThese are the exact texts. To send a failed one again, propose it again with the same text "
        "and recipient (harbor-messages propose / an email approval); he taps once."
    )
    return "\n\n".join(lines) + tail, {"items": items}
