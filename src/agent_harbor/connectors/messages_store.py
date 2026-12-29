"""Read-only reader of Messages' chat.db (the design notes; contract by
N0 0099, filled by M1 0106). Same shape as connectors/mail_store.py: runs only inside the worker
(the pinned Python with Full Disk Access), in a child process with a hard 20 s timeout, never in
the coordinator, never over SSH, never written.

How chat.db is opened (design 3.1 and 1.5): `file:<path>?mode=ro` with `uri=True`, then
`PRAGMA query_only=1`, busy timeout 2 s. There is NO `immutable=1` fallback: chat.db is a WAL
database that Messages writes while we read, and recent texts often sit only in the WAL; an
immutable open would miss them or read garbage (sqlite.org/uri.html). A busy or locked database
raises MessagesStoreBusy (retried next tick).

Guards (fail closed):
- The parent API refuses to start a reader child inside the coordinator process (the
  coordinator never reads chat.db: CLAUDE.md Rule 1, handoff section 1 TCC rule) and, for a path
  under ~/Library, from an SSH session (no Full Disk Access there: an invisible TCC prompt, the
  2026-10-26 outage pattern). Both raise MessagesStoreRefused.
- Schema gate (handoff item 3): `schema_check` (the `messages_schema` preview, PRAGMA table_info
  only, no rows) records a pass in `<state dir>/messages-schema.json`. `scan` and
  `replied_since` refuse with MessagesStoreNotChecked until that pass exists, and every scan
  re-checks the schema in the child before reading a row. A mismatch raises
  MessagesStoreFormatChanged and removes the pass (the watcher stops with an incident until the
  module is fixed and the preview passes again).

Contract (signatures fixed by N0; keyword extras are optional):

    schema_check(path=None, *, state_dir=None) -> Result
        Result.data {"tables": {table: [columns]}, "ok": bool, "problems": [...], "file_id"}.
    scan(person, scope, *, after_rowid, file_id=None, limit=50, path=None, seen=(), context=5,
         state_dir=None) -> Result
        after_rowid None = first run: a silent baseline (cursor = max ROWID, no items).
        Result.data {"items": [...design 3.2 fields...], "max_rowid", "file_id", "rescan": bool,
        "baseline": bool, "has_more": bool, "cursor": {"last_rowid", "file_id"},
        "newest_at", "skipped"}. Texts are cut to 1,500 chars and never stored (T3).
    replied_since(person, scope, chat_guid, since, path=None) -> Result
        yes/no plus the time of a later is_from_me = 1 row (never its text).

Errors: MessagesStoreBusy (retried next tick), MessagesStoreFormatChanged (watcher stops with an
incident), MessagesStoreUnavailable (no chat.db), MessagesStoreNotChecked (schema gate),
MessagesStoreRefused (wrong process), ConnectorTimeout (from _subproc).

Schema note (2026-10-29): the column map comes from the community reverse engineering listed in
the design (1.5), not from the mini's chat.db (no TCC risk tonight). The `messages_schema`
preview, run from the worker under launchd, is the check against the real file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

from agent_harbor.awareness._contract import Result
from agent_harbor.connectors._subproc import ConnectorError, child_main, run_child

SCAN_LIMIT = 50
TEXT_CAP = 1500
CONTEXT_CAP = 300  # chars per context line (design 4.1: the last 5 messages of that chat)
CONTEXT_N = 5
CHILD_TIMEOUT_S = 20.0
BUSY_TIMEOUT_S = 2.0
RESCAN_WINDOW_S = 24 * 3600  # design 3.3: a rescan never goes back further than 24 h
APPLE_EPOCH = 978307200  # 2001-01-01 UTC in Unix seconds
NS_THRESHOLD = 10**12  # message.date above this is nanoseconds (recent macOS), else seconds
UNREADABLE = "(text could not be read)"  # design 1.5 uncertain 8: never guessed
GATE_FILE = "messages-schema.json"
DEFAULT_PATH = Path.home() / "Library" / "Messages" / "chat.db"
LIBRARY = Path.home() / "Library"

# Tables and columns the reader depends on (design 1.5). ROWID is implicit.
REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "message": frozenset(
        {
            "guid",
            "text",
            "attributedBody",
            "handle_id",
            "date",
            "is_from_me",
            "service",
            "associated_message_type",
            "cache_has_attachments",
        }
    ),
    "handle": frozenset({"id", "service"}),
    "chat": frozenset({"guid", "chat_identifier", "display_name", "service_name"}),
    "chat_message_join": frozenset({"chat_id", "message_id"}),
    "chat_handle_join": frozenset({"chat_id", "handle_id"}),
    "attachment": frozenset({"mime_type", "transfer_name", "total_bytes"}),
    "message_attachment_join": frozenset({"message_id", "attachment_id"}),
}


class MessagesStoreError(ConnectorError):
    code = "messages_error"


class MessagesStoreFormatChanged(MessagesStoreError):
    """chat.db does not have the layout this reader was written for. Fail closed."""

    code = "format_changed"


class MessagesStoreUnavailable(MessagesStoreError):
    """No chat.db at the expected place, or it cannot be opened."""

    code = "unavailable"


class MessagesStoreBusy(MessagesStoreError):
    """Messages was writing; retry on the next tick."""

    code = "busy"


class MessagesStoreNotChecked(MessagesStoreError):
    """No passing schema check recorded yet (`messages_schema` preview): the reader refuses."""

    code = "not_checked"


class MessagesStoreRefused(MessagesStoreError):
    """Called from a process that must never open chat.db (coordinator, SSH)."""

    code = "refused"


_ERRORS = {
    c.code: c
    for c in (
        MessagesStoreFormatChanged,
        MessagesStoreUnavailable,
        MessagesStoreBusy,
        MessagesStoreNotChecked,
        MessagesStoreRefused,
    )
}


# ---------------------------------------------------------------- pure helpers (both sides)


def default_path(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env["HARBOR_MESSAGES_DB"]) if env.get("HARBOR_MESSAGES_DB") else DEFAULT_PATH


def default_state_dir(env=None) -> Path:
    env = os.environ if env is None else env
    if env.get("HARBOR_ENGINE_STATE_DIR"):
        return Path(env["HARBOR_ENGINE_STATE_DIR"])
    return Path.home() / "agent-harbor" / "run" / "engine"


def to_unix(value) -> float | None:
    """message.date -> Unix seconds. Nanoseconds since 2001 on recent macOS, seconds on old ones
    (told apart by magnitude, design 3.2). None / 0 -> None."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    secs = value / 1e9 if value > NS_THRESHOLD else float(value)
    return secs + APPLE_EPOCH


def iso(unix: float | None) -> str | None:
    if unix is None:
        return None
    return datetime.fromtimestamp(unix, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def is_short_code(handle: str | None) -> bool:
    """A 4 to 6 digit sender (design 3.4)."""
    return bool(re.fullmatch(r"\d{4,6}", (handle or "").strip()))


def normalize_handle(handle: str | None) -> str:
    """E.164 for phones (10 digits -> +1..., the mini's home region), lower case for emails,
    short codes as their digits. Anything else is kept trimmed (T3 data, never a target)."""
    h = (handle or "").strip()
    if not h:
        return ""
    if "@" in h:
        return h.lower()
    digits = re.sub(r"\D", "", h)
    if is_short_code(digits) and not h.startswith("+"):
        return digits
    if h.startswith("+") and 7 <= len(digits) <= 15:
        return "+" + digits
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if 7 <= len(digits) <= 15 and re.fullmatch(r"[\d\s().+-]+", h):
        return "+" + digits
    return h[:100]


def is_group_guid(guid: str | None) -> bool:
    return ";+;" in (guid or "")


def decode_attributed_body(blob) -> str | None:
    """The words of an `attributedBody` (NSAttributedString in Apple's typedstream format) or None
    when it cannot be read (design 1.5): find the NSString marker, then the `+` byte, then the
    length (0x81: two-byte little endian follows; 0x82: four bytes), then UTF-8. Never guesses."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    b = bytes(blob)
    i = b.find(b"NSString")
    if i < 0:
        return None
    j = b.find(b"+", i + 8, i + 8 + 16)
    if j < 0:
        return None
    k = j + 1
    if k >= len(b):
        return None
    lead = b[k]
    if lead == 0x81:
        if k + 3 > len(b):
            return None
        n, start = int.from_bytes(b[k + 1 : k + 3], "little"), k + 3
    elif lead == 0x82:
        if k + 5 > len(b):
            return None
        n, start = int.from_bytes(b[k + 1 : k + 5], "little"), k + 5
    elif lead < 0x80:
        n, start = lead, k + 1
    else:
        return None
    if n <= 0 or start + n > len(b):
        return None
    try:
        return b[start : start + n].decode("utf-8")
    except UnicodeDecodeError:
        return None


def message_text(text, body) -> tuple[str, str]:
    """(text, state): state "ok", "empty" (no words at all) or "unreadable"."""
    if isinstance(text, str) and text.strip():
        return text, "ok"
    if body is None or (isinstance(body, (bytes, bytearray)) and not body):
        return "", "empty"
    decoded = decode_attributed_body(body)
    if decoded is None:
        return UNREADABLE, "unreadable"
    # U+FFFC is the attachment placeholder: an attachment-only message has no words
    words = decoded.replace("￼", "").strip()
    return (decoded, "ok") if words else ("", "empty")


def cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


# ---------------------------------------------------------------- guards and the schema gate


def _in_coordinator() -> bool:
    """True inside the coordinator process (it imports its service module; the worker never
    does). Rule 1 and the TCC rule: the coordinator never opens chat.db."""
    return "agent_harbor.coordinator.service" in sys.modules


def _over_ssh(env=None) -> bool:
    env = os.environ if env is None else env
    return any(env.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))


def _guard(path: Path) -> None:
    if _in_coordinator():
        raise MessagesStoreRefused("chat.db is read only inside the worker, never in the coordinator")
    try:
        under_library = Path(path).resolve().is_relative_to(LIBRARY.resolve())
    except OSError:
        under_library = True
    if under_library and _over_ssh():
        raise MessagesStoreRefused("chat.db is never read over SSH (no Full Disk Access: TCC prompt)")


def gate_path(state_dir=None) -> Path:
    return Path(state_dir or default_state_dir()) / GATE_FILE


def gate_passed(state_dir=None) -> dict | None:
    """The recorded passing schema check, or None."""
    try:
        data = json.loads(gate_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("ok") is True else None


def _write_gate(state_dir, data: dict) -> None:
    p = gate_path(state_dir)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, sort_keys=True)
    os.replace(tmp, p)


def clear_gate(state_dir=None) -> None:
    try:
        gate_path(state_dir).unlink()
    except OSError:
        pass


def _digest(tables: dict) -> str:
    """Hash of the required columns present (stable across Apple adding unrelated columns)."""
    keep = {t: sorted(set(cols) & REQUIRED_COLUMNS.get(t, frozenset())) for t, cols in tables.items()}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------- parent side (the API)


def _need(person: str, scope: str) -> None:
    if not person or not scope:
        raise ValueError("person and scope are required")


def _call(request: dict, timeout: float):
    reply = run_child(__name__, request, timeout)
    if reply.get("ok"):
        return reply["result"]
    code = reply.get("error", "error")
    detail = reply.get("detail", "")
    cls = _ERRORS.get(code, MessagesStoreError)
    if cls is MessagesStoreFormatChanged:
        raise MessagesStoreFormatChanged(f"Messages database format changed: {detail}")
    raise cls(detail or code, code)


def schema_check(path=None, *, state_dir=None, timeout: float = CHILD_TIMEOUT_S) -> Result:
    """PRAGMA table_info of the needed tables only, no rows (the `messages_schema` gate). A pass
    is recorded for the reader; a mismatch removes any earlier pass. Never raises for a store
    problem: the answer says what happened (data["error"])."""
    p = Path(path) if path else default_path()
    try:
        _guard(p)
        res = _call({"op": "schema", "path": str(p)}, timeout)
    except ConnectorError as e:
        if isinstance(e, MessagesStoreFormatChanged):
            clear_gate(state_dir)
        return Result(False, f"chat.db schema check failed: {e}", {"ok": False, "error": e.code})
    ok = not res["problems"]
    data = {"ok": ok, "tables": res["tables"], "problems": res["problems"], "file_id": res["file_id"]}
    if ok:
        _write_gate(
            state_dir,
            {
                "ok": True,
                "file_id": res["file_id"],
                "digest": _digest(res["tables"]),
                "checked_at": time.time(),
            },
        )
        return Result(True, "chat.db schema OK", data)
    clear_gate(state_dir)
    return Result(False, "chat.db schema mismatch: " + "; ".join(res["problems"]), data)


def scan(
    person: str,
    scope: str,
    *,
    after_rowid: int | None,
    file_id: str | None = None,
    limit: int = SCAN_LIMIT,
    path=None,
    seen=(),
    context: int = CONTEXT_N,
    state_dir=None,
    now: float | None = None,
    timeout: float = CHILD_TIMEOUT_S,
) -> Result:
    """Incoming messages above the cursor (design 3.2, 3.3). Raises the MessagesStore* errors.

    `after_rowid` None: first run, a silent baseline (cursor = max ROWID, no items). A cursor
    above the highest ROWID, or a different `file_id` (device:inode), rescans the last 24 h and
    dedupes on guid against `seen` ("msg:<guid>" keys or bare guids)."""
    _need(person, scope)
    p = Path(path) if path else default_path()
    _guard(p)
    if gate_passed(state_dir) is None:
        raise MessagesStoreNotChecked("no passing chat.db schema check yet (run preview messages_schema)")
    req = {
        "op": "scan",
        "path": str(p),
        "after_rowid": None if after_rowid is None else int(after_rowid),
        "file_id": file_id,
        "limit": max(1, min(int(limit), SCAN_LIMIT)),
        "context": max(0, min(int(context), CONTEXT_N)),
        "now": time.time() if now is None else float(now),
    }
    try:
        res = _call(req, timeout)
    except MessagesStoreFormatChanged:
        clear_gate(state_dir)
        raise
    seen_set = {str(k).removeprefix("msg:") for k in seen if isinstance(k, str)}
    items, batch = [], set()
    for it in res["items"]:
        g = it["guid"]
        if g in batch or (res["rescan"] and g in seen_set):
            continue  # rescan dedupe (design 3.3)
        batch.add(g)
        items.append(it)
    data = {**res, "items": items, "person": person, "scope": scope}
    return Result(True, f"{len(items)} new text(s)", data)


def replied_since(
    person: str,
    scope: str,
    chat_guid: str,
    since,
    path=None,
    *,
    state_dir=None,
    timeout: float = CHILD_TIMEOUT_S,
) -> Result:
    """Whether he wrote in that chat after `since` (ISO time or Unix seconds), and when. Never the
    text (design 3.2, 6.3)."""
    _need(person, scope)
    p = Path(path) if path else default_path()
    _guard(p)
    if gate_passed(state_dir) is None:
        raise MessagesStoreNotChecked("no passing chat.db schema check yet (run preview messages_schema)")
    if isinstance(since, str):
        try:
            since_s = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return Result(False, f"bad time {since!r}", {"replied": False})
    else:
        since_s = float(since)
    res = _call({"op": "replied", "path": str(p), "chat_guid": str(chat_guid), "since": since_s}, timeout)
    return Result(True, "replied" if res["replied"] else "no reply", res)


# ---------------------------------------------------------------- child side (touches chat.db)


def _connect(path: Path) -> sqlite3.Connection:
    """Read-only: mode=ro URI plus query_only (a write attempt fails). No immutable fallback."""
    if not path.is_file():
        raise MessagesStoreUnavailable(f"no chat.db at {path}")
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_S)
        conn.execute("PRAGMA query_only=1")
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            raise MessagesStoreBusy(f"chat.db busy: {e}") from None
        raise MessagesStoreUnavailable(f"cannot open chat.db: {e}") from None
    return conn


def _file_id(path: Path) -> str:
    st = path.stat()
    return f"{st.st_dev}:{st.st_ino}"


def _table_info(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """PRAGMA table_info of the needed tables only: column names, never a row."""
    return {t: [row[1] for row in conn.execute(f"PRAGMA table_info({t})")] for t in REQUIRED_COLUMNS}


def _problems(tables: dict[str, list[str]]) -> list[str]:
    out = []
    for t, cols in REQUIRED_COLUMNS.items():
        have = set(tables.get(t) or ())
        if not have:
            out.append(f"table {t} missing")
            continue
        missing = sorted(cols - have)
        if missing:
            out.append(f"{t} lacks {', '.join(missing)}")
    return out


def _busy(e: sqlite3.OperationalError) -> bool:
    s = str(e)
    return "locked" in s or "busy" in s


def _schema(req: dict) -> dict:
    path = Path(req["path"])
    conn = _connect(path)
    try:
        tables = _table_info(conn)
    except sqlite3.OperationalError as e:
        if _busy(e):
            raise MessagesStoreBusy(f"chat.db busy: {e}") from None
        raise MessagesStoreUnavailable(f"cannot read chat.db: {e}") from None
    finally:
        conn.close()
    return {"tables": tables, "problems": _problems(tables), "file_id": _file_id(path)}


# Apple date in seconds, whatever the unit: used for the 24 h rescan bound
_DATE_S = f"(CASE WHEN m.date > {NS_THRESHOLD} THEN m.date / 1000000000 ELSE m.date END)"
_INCOMING = "m.is_from_me = 0 AND COALESCE(m.associated_message_type, 0) = 0"


def _participants(conn, chat_rowid: int) -> list[str]:
    rows = conn.execute(
        "SELECT h.id FROM chat_handle_join chj JOIN handle h ON h.ROWID = chj.handle_id"
        " WHERE chj.chat_id = ? ORDER BY h.ROWID LIMIT 50",
        (chat_rowid,),
    ).fetchall()
    return sorted({normalize_handle(r[0]) for r in rows if r[0]})


def _attachments(conn, msg_rowid: int) -> list[dict]:
    rows = conn.execute(
        "SELECT a.mime_type, a.transfer_name, a.total_bytes FROM message_attachment_join maj"
        " JOIN attachment a ON a.ROWID = maj.attachment_id WHERE maj.message_id = ? LIMIT 20",
        (msg_rowid,),
    ).fetchall()
    return [
        {
            "mime_type": str(r[0] or "")[:100],
            "transfer_name": str(r[1] or "")[:120],
            "size": int(r[2]) if isinstance(r[2], int) else None,
        }
        for r in rows
    ]


def _context(conn, chat_rowid: int, msg_rowid: int, n: int) -> list[dict]:
    """The last n messages of that chat before this one, both directions (design 4.1)."""
    if n <= 0:
        return []
    rows = conn.execute(
        "SELECT m.is_from_me, m.date, m.text, m.attributedBody FROM chat_message_join cmj"
        " JOIN message m ON m.ROWID = cmj.message_id WHERE cmj.chat_id = ? AND m.ROWID < ?"
        " AND COALESCE(m.associated_message_type, 0) = 0 ORDER BY m.ROWID DESC LIMIT ?",
        (chat_rowid, msg_rowid, n),
    ).fetchall()
    out = []
    for r in reversed(rows):
        text, _ = message_text(r[2], r[3])
        out.append({"from_me": bool(r[0]), "when": iso(to_unix(r[1])), "text": cut(text, CONTEXT_CAP)})
    return out


def _scan(req: dict) -> dict:
    path = Path(req["path"])
    conn = _connect(path)
    try:
        try:
            tables = _table_info(conn)
            problems = _problems(tables)
            if problems:  # checked before every scan; never guesses (design 3.1)
                raise MessagesStoreFormatChanged("; ".join(problems))
            return _scan_rows(conn, path, req)
        except sqlite3.OperationalError as e:
            if _busy(e):
                raise MessagesStoreBusy(f"chat.db busy: {e}") from None
            raise MessagesStoreFormatChanged(f"query failed: {e}") from None
    finally:
        conn.close()


def _scan_rows(conn, path: Path, req: dict) -> dict:
    fid = _file_id(path)
    max_rowid = int(conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0])
    newest = conn.execute("SELECT MAX(date) FROM message").fetchone()[0]
    out = {
        "file_id": fid,
        "max_rowid": max_rowid,
        "newest_at": iso(to_unix(newest)),
        "baseline": False,
        "rescan": False,
        "has_more": False,
        "skipped": 0,
        "items": [],
    }
    after = req.get("after_rowid")
    if after is None:  # first run: silent baseline (design 3.3)
        out["baseline"] = True
        out["cursor"] = {"last_rowid": max_rowid, "file_id": fid}
        return out
    after = int(after)
    limit = int(req["limit"])
    rescan = after > max_rowid or (req.get("file_id") not in (None, "", fid))
    sel = (
        "SELECT m.ROWID, m.guid, m.text, m.attributedBody, m.date, m.service, h.id,"
        " m.cache_has_attachments FROM message m LEFT JOIN handle h ON h.ROWID = m.handle_id"
    )
    if rescan:
        cutoff = float(req["now"]) - RESCAN_WINDOW_S - APPLE_EPOCH
        where, args = f" WHERE {_INCOMING} AND {_DATE_S} >= ?", (cutoff,)
        skipped_where, skipped_args = f"{_DATE_S} >= ?", (cutoff,)
    else:
        where, args = f" WHERE {_INCOMING} AND m.ROWID > ?", (after,)
        skipped_where, skipped_args = "m.ROWID > ?", (after,)
    rows = conn.execute(sel + where + " ORDER BY m.ROWID LIMIT ?", (*args, limit + 1)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    # his own messages and tapbacks above the cursor: counted, never returned (design 4.4)
    last = rows[-1][0] if (has_more and rows) else max_rowid
    out["skipped"] = int(
        conn.execute(
            f"SELECT COUNT(*) FROM message m WHERE {skipped_where} AND m.ROWID <= ? AND NOT ({_INCOMING})",
            (*skipped_args, last),
        ).fetchone()[0]
    )
    for r in rows:
        rowid, guid, text, body, date, service, handle, has_att = r
        chat = conn.execute(
            "SELECT c.ROWID, c.guid, c.display_name, c.service_name FROM chat_message_join cmj"
            " JOIN chat c ON c.ROWID = cmj.chat_id WHERE cmj.message_id = ? ORDER BY c.ROWID LIMIT 1",
            (rowid,),
        ).fetchone()
        words, state = message_text(text, body)
        chat_guid = chat[1] if chat else ""
        group = is_group_guid(chat_guid)
        out["items"].append(
            {
                "rowid": int(rowid),
                "guid": str(guid or f"rowid:{rowid}"),
                "when": iso(to_unix(date)),
                "handle": normalize_handle(handle),
                "service": str(service or (chat[3] if chat else "") or "")[:20],
                "chat_guid": str(chat_guid or "")[:200],
                "is_group": group,
                "group_name": str(chat[2] or "")[:200] if (chat and group and chat[2]) else "",
                "participants": _participants(conn, chat[0]) if chat else [],
                "text": cut(words, TEXT_CAP),
                "text_state": state,
                "attachments": _attachments(conn, rowid) if has_att else [],
                "context": _context(conn, chat[0], rowid, int(req.get("context") or 0)) if chat else [],
            }
        )
    out["rescan"] = rescan
    out["has_more"] = has_more
    out["cursor"] = {"last_rowid": int(last), "file_id": fid}
    return out


def _replied(req: dict) -> dict:
    path = Path(req["path"])
    conn = _connect(path)
    try:
        cutoff = float(req["since"]) - APPLE_EPOCH
        row = conn.execute(
            f"SELECT MAX(m.date) FROM message m JOIN chat_message_join cmj ON cmj.message_id = m.ROWID"
            f" JOIN chat c ON c.ROWID = cmj.chat_id WHERE c.guid = ? AND m.is_from_me = 1"
            f" AND {_DATE_S} > ?",
            (req["chat_guid"], cutoff),
        ).fetchone()
    except sqlite3.OperationalError as e:
        if _busy(e):
            raise MessagesStoreBusy(f"chat.db busy: {e}") from None
        raise MessagesStoreFormatChanged(f"query failed: {e}") from None
    finally:
        conn.close()
    at = iso(to_unix(row[0])) if row and row[0] else None
    return {"replied": at is not None, "at": at}


if __name__ == "__main__":
    child_main({"schema": _schema, "scan": _scan, "replied": _replied}, errors=(MessagesStoreError,))
