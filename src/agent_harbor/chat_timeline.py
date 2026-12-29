"""Topic timeline and shared history for chat turns (task 0131, CHAT_EXPERIENCE_DESIGN 3.4).

Coordinator side, plain code (Rule 1): it only selects rows; the worker's context builder
(worker/context.py) renders them.

    lease_fields(c, task, agent_id) -> {"timeline": {...}, "other_chats": [...]} | {}
        Called from memory.lease_context for plain chat turns (switch `topic_timeline`).
        timeline = {"items": [{at, who, text, kind}], "earlier": N, "upto": {message_id, outbound_id}}
        Items: everything posted in this topic that the model has not seen, oldest first, newer
        than the conversation's cursors (migration 0052: model_seen_message_id /
        model_seen_outbound_id) and its /new floor:
          - `message` rows: Pilot notes, other agents' replies, program posts, his own messages a
            desk handled without a model turn (e.g. "Pagado" taken by the matters desk);
          - `outbound_message` rows posted to this chat/thread without a conversation id (cards,
            alerts, briefs: rows WITH a conversation id are already `message` rows once sent).
        Never: this turn's own message, earlier chat prompts (the model saw them), this agent's own
        replies (any lane of the same host), slash commands, unsent rows.
        At most MAX_ITEMS items of ITEM_CHARS each (older ones counted in "earlier").
        other_chats (General and All Agents only, never project topics): the last OTHER_TURNS
        user/agent turns from his other conversations in the last 24 h, OTHER_CHARS each.

    advance(c, conversation_id, upto) -> None
        After a successful chat turn (service._record_memory): the cursors move up to what the
        worker reports it put in front of the model (clamped to rows that exist; never back).

Fresh sessions also get more history: memory.RECENT_MESSAGES_V2 (16 x 1,200) while the switch is on.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime, timedelta

log = logging.getLogger("agent_harbor.chat_timeline")

SWITCH = "topic_timeline"
MAX_ITEMS = 12
ITEM_CHARS = 400
SCAN_LIMIT = 200  # rows read per source; anything older only counts toward "earlier"
OTHER_TURNS = 6
OTHER_CHARS = 300
OTHER_HOURS = 24
GENERAL_KEYS = ("general", "all_agents")


def enabled() -> bool:
    try:
        from agent_harbor.awareness import switches

        return bool(switches.enabled(SWITCH))
    except Exception:  # noqa: BLE001 - missing = on
        return True


def _col(row, key, default=None):
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _who_author(author: str | None) -> str:
    from agent_harbor import agents as registry

    a = author or ""
    if a == "user":
        return "Owner"
    if a == "coordinator":
        return registry.coordinator().display
    if a.startswith("program:"):
        return a.split(":", 1)[1] or "program"
    return registry.display_name(a, fallback=a or "?")


def _who_kind(kind: str | None) -> str:
    from agent_harbor import agents as registry

    k = kind or "reply"
    if k.startswith("agent:"):
        return _who_author(k.split(":", 1)[1])
    if k.startswith("channel:"):
        return k.split(":", 1)[1] or "program"
    pilot = registry.coordinator().display
    if k in ("coordinator", "reply"):
        return pilot
    return f"{pilot} ({k.split(':', 1)[0]})"  # cards and alerts: matter, incident, attention...


def _clip(text: str | None, cap: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= cap else t[: cap - 3].rstrip() + "..."


def _is_general(conv) -> bool:
    key = _col(conv, "topic_key")
    return key is None or key in GENERAL_KEYS


def _same_host(a: str | None, b: str | None) -> bool:
    from agent_harbor.lanes import host_of

    return bool(a) and bool(b) and host_of(a) == host_of(b)


def plain_chat(task) -> bool:
    """A plain chat turn (awareness session kind "chat"): not an engine/preview/act/run step."""
    if _col(task, "kind") != "chat":
        return False
    try:
        from agent_harbor.awareness.brief import session_kind

        return session_kind(task) == "chat"
    except Exception:  # noqa: BLE001
        return _col(task, "capability_class") is None


def lease_fields(c: sqlite3.Connection, task, agent_id: str, now: datetime | None = None) -> dict:
    """See the module docstring. Never raises: a failure means no timeline (logged)."""
    try:
        if not plain_chat(task) or not enabled():
            return {}
        conv = c.execute(
            "SELECT * FROM conversation WHERE conversation_id=?", (task["conversation_id"],)
        ).fetchone()
        if conv is None:
            return {}
        out: dict = {"timeline": timeline(c, task, conv, agent_id)}
        if _is_general(conv):
            oc = other_chats(c, conv, now=now)
            if oc:
                out["other_chats"] = oc
        return out
    except (sqlite3.Error, KeyError, IndexError, TypeError, ValueError) as e:
        log.warning("chat timeline: not built for task %s: %s", _col(task, "task_id"), e)
        return {}


def timeline(c: sqlite3.Connection, task, conv, agent_id: str) -> dict:
    cid = int(conv["conversation_id"])
    floor = int(_col(conv, "context_floor_message_id") or 0)
    seen_m = max(int(_col(conv, "model_seen_message_id") or 0), floor)
    seen_o = int(_col(conv, "model_seen_outbound_id") or 0)
    thread = int(conv["message_thread_id"] or 0)
    tid = int(task["task_id"])
    items: list[tuple[str, int, dict]] = []  # (created_at, order, item)
    rows = c.execute(
        "SELECT m.message_id, m.direction, m.author, m.task_id, m.text, m.created_at, t.kind AS tkind"
        " FROM message m LEFT JOIN task t ON t.task_id = m.task_id"
        " WHERE m.conversation_id=? AND m.message_id>? ORDER BY m.message_id DESC LIMIT ?",
        (cid, seen_m, SCAN_LIMIT),
    ).fetchall()
    for r in rows:
        if r["task_id"] == tid:
            continue  # this turn's own message (it ends the prompt)
        text = str(r["text"] or "")
        if r["direction"] == "in":
            if r["tkind"] == "chat" or text.lstrip().startswith("/"):
                continue  # an earlier chat prompt (seen) or a command (its answer is listed)
            who = "Owner"
        else:
            if r["tkind"] == "chat" and (_same_host(r["author"], agent_id) or r["author"] == "coordinator"):
                continue  # this agent's own reply, or Pilot's note about a chat turn ("queued ...")
            who = _who_author(r["author"])
        items.append(
            (str(r["created_at"]), int(r["message_id"]), {"at": r["created_at"], "who": who,
                                                          "text": _clip(text, ITEM_CHARS), "kind": "message"})
        )
    orows = c.execute(
        "SELECT id, kind, text, created_at, sent_at FROM outbound_message"
        " WHERE conversation_id IS NULL AND chat_id=? AND COALESCE(message_thread_id, 0)=?"
        " AND id>? AND status='sent'"
        # task 0138: WP8's voice-note copy of a reply (kind 'voice', gateway/voice_reply.KIND) is not
        # a post of its own: the text reply is already in the history
        " AND COALESCE(kind, '') != 'voice' ORDER BY id DESC LIMIT ?",
        (conv["chat_id"], thread, seen_o, SCAN_LIMIT),
    ).fetchall()
    for r in orows:
        at = r["sent_at"] or r["created_at"]
        items.append(
            (str(at), 10**12 + int(r["id"]), {"at": at, "who": _who_kind(r["kind"]),
                                              "text": _clip(r["text"], ITEM_CHARS), "kind": "post"})
        )
    items.sort(key=lambda x: (x[0], x[1]))
    shown = [i for _, _, i in items[-MAX_ITEMS:]]
    earlier = max(0, len(items) - MAX_ITEMS)
    max_m = c.execute("SELECT MAX(message_id) FROM message WHERE conversation_id=?", (cid,)).fetchone()[0]
    max_o = c.execute(
        "SELECT MAX(id) FROM outbound_message WHERE conversation_id=?"
        " OR (chat_id=? AND COALESCE(message_thread_id, 0)=?)",
        (cid, conv["chat_id"], thread),
    ).fetchone()[0]
    return {
        "items": shown,
        "earlier": earlier,
        "upto": {"message_id": int(max_m or 0), "outbound_id": int(max_o or 0)},
    }


def other_chats(c: sqlite3.Connection, conv, now: datetime | None = None) -> list[dict]:
    """His last user/agent turns in his other conversations of the same chat (24 h), oldest first."""
    from agent_harbor.db.repository import iso

    now = now or datetime.now(UTC)
    since = iso(now - timedelta(hours=OTHER_HOURS))
    rows = c.execute(
        "SELECT m.author, m.text, m.created_at, v.title, v.topic_key FROM message m"
        " JOIN conversation v ON v.conversation_id = m.conversation_id"
        " WHERE v.chat_id=? AND v.conversation_id<>? AND m.created_at>=? AND m.author<>'coordinator'"
        " AND m.author NOT LIKE 'program:%' AND COALESCE(v.topic_key, '')<>'alerts'"
        " AND m.message_id > COALESCE(v.context_floor_message_id, 0)"
        " ORDER BY m.message_id DESC LIMIT ?",
        (conv["chat_id"], conv["conversation_id"], since, OTHER_TURNS),
    ).fetchall()
    out = []
    for r in reversed(rows):
        text = str(r["text"] or "")
        if r["author"] == "user" and text.lstrip().startswith("/"):
            continue
        out.append(
            {
                "at": r["created_at"],
                "who": _who_author(r["author"]),
                "topic": r["title"],
                "text": _clip(text, OTHER_CHARS),
            }
        )
    return out


def advance(c: sqlite3.Connection, conversation_id: int, upto: dict | None) -> bool:
    """Move the topic's cursors up to `upto` (never back, never past rows that exist)."""
    if not isinstance(upto, dict):
        return False
    try:
        m = int(upto.get("message_id") or 0)
        o = int(upto.get("outbound_id") or 0)
    except (TypeError, ValueError):
        return False
    if m <= 0 and o <= 0:
        return False
    try:
        conv = c.execute(
            "SELECT chat_id, message_thread_id FROM conversation WHERE conversation_id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            return False
        max_m = c.execute(
            "SELECT MAX(message_id) FROM message WHERE conversation_id=?", (conversation_id,)
        ).fetchone()[0] or 0
        max_o = c.execute(
            "SELECT MAX(id) FROM outbound_message WHERE conversation_id=?"
            " OR (chat_id=? AND COALESCE(message_thread_id, 0)=?)",
            (conversation_id, conv["chat_id"], int(conv["message_thread_id"] or 0)),
        ).fetchone()[0] or 0
        c.execute(
            "UPDATE conversation SET"
            " model_seen_message_id = MAX(COALESCE(model_seen_message_id, 0), ?),"
            " model_seen_outbound_id = MAX(COALESCE(model_seen_outbound_id, 0), ?)"
            " WHERE conversation_id=?",
            (min(m, int(max_m)), min(o, int(max_o)), conversation_id),
        )
        return True
    except sqlite3.Error as e:
        log.warning("chat timeline: cursor of conversation %s not advanced: %s", conversation_id, e)
        return False
