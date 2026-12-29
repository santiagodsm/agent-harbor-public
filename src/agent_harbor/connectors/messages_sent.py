"""chat.db lookups for sending texts (task 0109 M4; the design notes, 5.3, 5.4).

Built on M1's reader (connectors/messages_store.py): the same read-only connection (`mode=ro` +
`query_only`), the same guards (never in the coordinator, never over SSH), the same schema gate
(nothing is read until `messages_schema` passed) and the same child process with a hard timeout.
It adds three small queries M1's contract does not have:

    find_sent(person, scope, *, to, chat, body, since, path=None, wait_s=30) -> Result
        the post-send check: a new is_from_me = 1 row whose text has the same sha256 as the
        approved body, sent after `since`. data {"state": right|wrong|none, "guid", "chat_guid",
        "handle", "at"}. The text itself never leaves the child (only its hash is compared).
    chat_info(person, scope, chat_guid, path=None) -> Result
        a group's participants, name, service and how many texts he sent there (5.3: only a group
        that already exists with at least one message from him).
    last_service(person, scope, handle, path=None) -> Result
        the service of the latest 1:1 chat with that handle (5.2 step 2), or None.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path

from agent_harbor.awareness._contract import Result
from agent_harbor.connectors import messages_store as MS
from agent_harbor.connectors._subproc import child_main, run_child

TIMEOUT_S = 10.0
POLL_S = 1.5
SLACK_S = 5.0  # the send started a moment before the row's date
WRONG_GRACE_S = 6.0  # a wrong-only match waits this long for the right row


def _gate(person: str, scope: str, path, state_dir) -> Path:
    MS._need(person, scope)
    p = Path(path) if path else MS.default_path()
    MS._guard(p)
    if MS.gate_passed(state_dir) is None:
        raise MS.MessagesStoreNotChecked("no passing chat.db schema check yet (run preview messages_schema)")
    return p


def _call(request: dict, timeout: float):
    reply = run_child(__name__, request, timeout)
    if reply.get("ok"):
        return reply["result"]
    code = reply.get("error", "error")
    cls = MS._ERRORS.get(code, MS.MessagesStoreError)
    raise cls(reply.get("detail") or code, code)


def sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def find_sent(
    person: str,
    scope: str,
    *,
    to: str = "",
    chat: str = "",
    body: str,
    since: float,
    path=None,
    state_dir=None,
    wait_s: float = 30.0,
    poll_s: float = POLL_S,
    sleep=time.sleep,
) -> Result:
    """Poll chat.db for the sent text for up to `wait_s` seconds (design 5.4)."""
    p = _gate(person, scope, path, state_dir)
    req = {
        "op": "sent",
        "path": str(p),
        "sha": sha(body),
        "since": float(since) - SLACK_S,
        "to": MS.normalize_handle(to) if to else "",
        "chat": chat or "",
    }
    deadline = time.monotonic() + max(0.0, wait_s)
    wrong_until = None
    while True:
        res = _call(req, TIMEOUT_S)
        t = time.monotonic()
        if res["state"] == "wrong" and wrong_until is None:
            # only a wrong match so far: look a few seconds more for the approved chat's own row
            # (review r2 should-fix 6) before calling it a wrong chat
            wrong_until = min(deadline, t + WRONG_GRACE_S)
        if res["state"] == "right" or t >= deadline or (wrong_until is not None and t >= wrong_until):
            return Result(res["state"] == "right", res["state"], res)
        sleep(poll_s)


def chat_info(person: str, scope: str, chat_guid: str, path=None, state_dir=None) -> Result:
    p = _gate(person, scope, path, state_dir)
    res = _call({"op": "chat", "path": str(p), "chat": chat_guid}, TIMEOUT_S)
    return Result(bool(res.get("exists")), "found" if res.get("exists") else "no such chat", res)


def last_service(person: str, scope: str, handle: str, path=None, state_dir=None) -> Result:
    p = _gate(person, scope, path, state_dir)
    res = _call({"op": "service", "path": str(p), "handle": MS.normalize_handle(handle)}, TIMEOUT_S)
    return Result(res.get("service") is not None, str(res.get("service")), res)


# ---------------------------------------------------------------- child side (touches chat.db)


def _q(conn, sql: str, args=()):
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as e:
        if MS._busy(e):
            raise MS.MessagesStoreBusy(f"chat.db busy: {e}") from None
        raise MS.MessagesStoreFormatChanged(f"query failed: {e}") from None


def _members(conn, chat_rowid: int) -> list[str]:
    rows = _q(
        conn,
        "SELECT h.id FROM chat_handle_join j JOIN handle h ON h.ROWID = j.handle_id WHERE j.chat_id=?",
        (chat_rowid,),
    )
    return sorted({MS.normalize_handle(r[0]) for r in rows if r[0]})


def _sent(req: dict) -> dict:
    conn = MS._connect(Path(req["path"]))
    try:
        cutoff = float(req["since"]) - MS.APPLE_EPOCH
        rows = _q(
            conn,
            f"SELECT m.ROWID, m.guid, m.text, m.attributedBody, m.date FROM message m WHERE m.is_from_me = 1"
            f" AND COALESCE(m.associated_message_type, 0) = 0 AND {MS._DATE_S} >= ?"
            " ORDER BY m.ROWID DESC LIMIT 200",
            (cutoff,),
        )
        # review r2 should-fix 6: every sent row with this text counts, not only the newest. He may
        # send the same words ("ok") to someone else from his iPhone inside the 30 s window: the
        # check is "right" when any matching row is in the approved chat, "wrong" only when none is.
        found = [
            (rowid, guid, date)
            for rowid, guid, text, body, date in rows
            if sha(MS.message_text(text, body)[0]) == req["sha"]
        ]
        if not found:
            return {"state": "none", "guid": None, "chat_guid": None, "handle": None, "at": None}
        want_to, want_chat = req.get("to") or "", req.get("chat") or ""
        wrong = None
        for rowid, guid, date in found:
            chats = _q(
                conn,
                "SELECT c.ROWID, c.guid, c.chat_identifier FROM chat_message_join j"
                " JOIN chat c ON c.ROWID = j.chat_id"
                " WHERE j.message_id=?",
                (rowid,),
            )
            at = MS.iso(MS.to_unix(date))
            for crow, cguid, ident in chats:
                members = _members(conn, crow)
                group = MS.is_group_guid(cguid)
                if want_chat:
                    ok = cguid == want_chat
                else:
                    ok = (not group) and (
                        members == [want_to] or (not members and MS.normalize_handle(ident) == want_to)
                    )
                if ok:
                    return {
                        "state": "right",
                        "guid": guid,
                        "chat_guid": cguid,
                        "handle": want_to or None,
                        "at": at,
                    }
                if wrong is None:
                    wrong = {
                        "state": "wrong",
                        "guid": guid,
                        "at": at,
                        "chat_guid": cguid,
                        "handle": None if group else (members[0] if members else MS.normalize_handle(ident)),
                    }
        return wrong or {
            "state": "wrong",
            "guid": found[0][1],
            "at": MS.iso(MS.to_unix(found[0][2])),
            "chat_guid": None,
            "handle": None,
        }
    finally:
        conn.close()


def _chat(req: dict) -> dict:
    conn = MS._connect(Path(req["path"]))
    try:
        rows = _q(
            conn, "SELECT ROWID, guid, display_name, service_name FROM chat WHERE guid=?", (req["chat"],)
        )
        if not rows:
            return {"exists": False}
        crow, guid, name, service = rows[0]
        mine = _q(
            conn,
            "SELECT COUNT(*) FROM chat_message_join j JOIN message m ON m.ROWID = j.message_id"
            " WHERE j.chat_id=? AND m.is_from_me = 1",
            (crow,),
        )[0][0]
        return {
            "exists": True,
            "group": MS.is_group_guid(guid),
            "name": name,
            "service": service,
            "participants": _members(conn, crow),
            "from_me": int(mine),
        }
    finally:
        conn.close()


def _service(req: dict) -> dict:
    conn = MS._connect(Path(req["path"]))
    try:
        want = req["handle"]
        rows = _q(
            conn,
            "SELECT c.ROWID, c.guid, c.service_name, c.chat_identifier FROM chat c"
            " ORDER BY c.ROWID DESC LIMIT 2000",
        )
        best = None
        for crow, guid, service, ident in rows:
            if MS.is_group_guid(guid):
                continue
            members = _members(conn, crow)
            if members == [want] or (not members and MS.normalize_handle(ident) == want):
                last = (
                    _q(conn, "SELECT MAX(message_date) FROM chat_message_join WHERE chat_id=?", (crow,))[0][0]
                    or 0
                )
                if best is None or last > best[0]:
                    best = (last, service)
        svc = best[1] if best and best[1] in ("iMessage", "SMS", "RCS") else None
        return {"service": svc}
    finally:
        conn.close()


if __name__ == "__main__":
    child_main({"sent": _sent, "chat": _chat, "service": _service}, errors=(MS.MessagesStoreError,))
