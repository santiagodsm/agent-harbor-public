"""Read new mail from Apple Mail's local store, read-only (the design notes).

No AppleEvents and no new TCC grant: the worker's pinned Python already has Full Disk Access,
which covers `~/Library/Mail`. Everything that touches the store runs in a child process with a
hard 20 s timeout (`_subproc.run_child`), never in the coordinator and never on an event loop.

What the reader does:
- Opens `~/Library/Mail/V10/MailData/Envelope Index` (SQLite) with `mode=ro` and a short busy
  timeout. Read-only means no lock contention with Mail; a busy store raises MailStoreBusy and
  the caller simply retries on its next tick.
- Checks the tables and columns it needs before every scan. A mismatch, or a store under a
  different `V<n>` folder, raises MailStoreFormatChanged ("Mail store format changed"): the
  watcher stops with an incident until this module is updated. It never guesses.
- Selects messages above the cursor, only in allowlisted accounts (decision 1: the account ids
  recorded in the setup session) and only in the `INBOX` and (optional) `Shelly` mailboxes. Task
  0063: nothing requires a Shelly label; the owner hands mail over on Telegram ("handle this").
  If such a label or mailbox exists it keeps working as below; if not, only INBOX is read. An empty
  allowlist is refused. A message belongs to such a mailbox when EITHER `messages.mailbox` is that
  mailbox (iCloud-style IMAP accounts: one row per copy) OR a `labels` row links it to that mailbox
  (Gmail, task 0060: every message is stored once under `[Gmail]/All Mail` and its INBOX/Shelly
  membership lives only in `labels`; the Gmail INBOX mailbox itself holds 0 rows). A message with
  both labels is returned once, as `Shelly` (the hand-off wins). Its `.emlx` is looked up under
  the mailbox it is really stored in (`messages.mailbox`), never under the label mailbox.
- Shelly re-check (task 0060): applying the Shelly label in Gmail to an OLDER message adds only a
  `labels` row (no new message row), so the row-id cursor never sees it. Every scan therefore also
  re-checks messages labelled Shelly with `date_received` in the last 30 days
  (`SHELLY_RECHECK_S`), whatever the cursor (`labels` is WITHOUT ROWID: there is no increasing id
  to track). A Shelly message is deduped on its own key `shelly:<Message-ID>` (`seen_key`), so an
  INBOX message seen earlier is reported once more, exactly once, as a hand-off. The caller
  records every key in `seen_keys(m)`. Re-check hits carry `recheck=True`; the child skips those
  whose key is already seen before reading any body, and hands back at most
  `SHELLY_RECHECK_MAX` per scan (the rest come next time).
- Hand-off check (review fix): a message counts as a Shelly hand-off only when its sender is one
  of the owner's own addresses (`owner_addresses`, from the mail allowlist file; default
  OWNER_ADDRESSES) OR it was first seen without the Shelly label (its plain Message-ID is in
  `seen`, its `shelly:` key is not) and gained it later. Anything else in Shelly (a stranger's mail
  that arrived already labelled, e.g. by a Gmail filter) is handed back as plain INBOX mail
  (`shelly_unverified=True`: normal triage and filters) and marks its `shelly:` key seen too, so it
  never turns into a hand-off later.
- INBOX label lookback (review fix): Gmail writes a message row first and its INBOX label a moment
  later; a probe in between moves the cursor past the row. Every scan therefore also re-reads
  messages with an INBOX label and `date_received` in the last 2 h (`INBOX_LOOKBACK_S`) below the
  cursor; the child skips the ones whose Message-ID is in `seen_recent` (the newest seen keys)
  before reading any body, at most SHELLY_RECHECK_MAX per scan.
- Rescan: if the cursor is above the store's highest row id, or the store file's identity
  (device + inode) changed (Mail rebuilt its index), the reader rescans the last 7 days and
  dedupes on the `Message-ID` header against the caller's `seen` set and within the batch.
- Reads each body from its `.emlx` file with Python's `email` module. A `.partial.emlx` (Mail
  holds only part of the message) or a missing file is returned with `partial` / `missing_body`
  set; the caller retries for up to `PARTIAL_RETRY_S`, then uses `harbor-mac mail body <id>`
  (`partial_action`).
- Search (task 0105 L1): `search` looks back up to 400 days for named senders, subject words or a
  query (allowlisted accounts, headers only by default, bounded by limit, cursor and a time
  budget); see the "Search" section below.
- Freshness: Mail must run for the store to change. `check_freshness` starts it once with
  `open -g -a Mail` (LaunchServices, no TCC prompt) when the newest message is older than 2 h in
  the daytime, and asks for an incident if the store is still stale 30 min later.

Schema note (2026-10-27, night 1): the column map below comes from Apple Mail's known V10
`Envelope Index` layout, not from the mini's real store (no TCC risk tonight). The supervised
setup session (PERSONAL_AGENT 6.7 step 8) verifies it against the real store; if it differs, only
REQUIRED_COLUMNS and the queries in `_scan` change.

Live check (task 0060, 2026-10-28): the mini's real V10 store has `labels(message_id, mailbox_id)`
exactly as above; Gmail INBOX membership is only there.
"""

from __future__ import annotations

import email
import email.message
import email.policy
import email.utils
import hashlib
import os
import re
import sqlite3
import subprocess
import time
import unicodedata
import urllib.parse
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.connectors._subproc import ConnectorError, child_main, run_child
from agent_harbor.owner_addresses import OWNER_ADDRESSES as _OWNER_ADDRESSES
from agent_harbor.personal import SETTINGS

STORE_VERSION = "V10"
DEFAULT_MAIL_ROOT = Path.home() / "Library" / "Mail"
SCAN_TIMEOUT_S = 20.0
BUSY_TIMEOUT_S = 2.0  # SQLite busy timeout inside the child
RESCAN_WINDOW_S = 7 * 24 * 3600
# Gmail labels show as mailboxes. All Mail is never selected by itself; it is only where Gmail
# messages labelled INBOX/Shelly are stored (and their .emlx found).
ALLOWED_MAILBOXES = ("INBOX", "Shelly")
DEFAULT_BATCH = 100
SHELLY = "Shelly"
SHELLY_KEY_PREFIX = "shelly:"
SHELLY_RECHECK_S = 30 * 24 * 3600  # how far back a newly applied Shelly label is noticed
SHELLY_RECHECK_MAX = 20  # re-check hits handed back per scan
SEEN_SHELLY_MAX = 5000  # shelly: keys sent to the child (it skips them before reading bodies)
INBOX_LOOKBACK_S = 2 * 3600  # INBOX labels written after the probe passed the row (Gmail)
SEEN_RECENT_MAX = 1000  # newest plain seen keys sent to the child for the lookback
# The owner's own addresses: a Shelly-labelled message from one of these is a hand-off. Overridden
# by `owner_addresses` in ~/agent-harbor/config/mail-allowlist.json.
OWNER_ADDRESSES = _OWNER_ADDRESSES  # one definition: agent_harbor/owner_addresses.py
MAX_BODY_CHARS = 64_000
PARTIAL_RETRY_S = 3600
STALE_AFTER_S = 2 * 3600
RELAUNCH_GRACE_S = 30 * 60
DAY_HOURS = (8, 22)  # local hours in which a stale store means Mail is not running

# Tables and columns the reader depends on. ROWID is implicit in SQLite, so it is not listed.
REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "messages": frozenset(
        {"global_message_id", "sender", "subject", "date_sent", "date_received", "mailbox", "deleted"}
    ),
    "subjects": frozenset({"subject"}),
    "addresses": frozenset({"address", "comment"}),
    "mailboxes": frozenset({"url"}),
    "message_global_data": frozenset({"message_id_header"}),
}
# Tables that may be absent (a store with only iCloud-style accounts), but when present must have
# these columns. Apple's V10 layout: labels(message_id -> messages.ROWID, mailbox_id ->
# mailboxes.ROWID), primary key (message_id, mailbox_id), WITHOUT ROWID, indexed on mailbox_id.
OPTIONAL_COLUMNS: dict[str, frozenset[str]] = {
    "labels": frozenset({"message_id", "mailbox_id"}),
}


class MailStoreError(ConnectorError):
    code = "mail_error"


class MailStoreFormatChanged(MailStoreError):
    """The store does not have the layout this reader was written for. Fail closed."""

    code = "format_changed"


class MailStoreUnavailable(MailStoreError):
    """No store at the expected place (Mail not set up, or the path is wrong)."""

    code = "unavailable"


class MailStoreBusy(MailStoreError):
    """Mail was writing; retry on the next tick."""

    code = "busy"


class MailStoreConfigError(MailStoreError):
    code = "config"


_ERRORS = {
    c.code: c
    for c in (MailStoreFormatChanged, MailStoreUnavailable, MailStoreBusy, MailStoreConfigError)
}


@dataclass(frozen=True)
class MailCursor:
    """Where the last scan stopped: the highest row id handed out and the store file's identity."""

    last_rowid: int = 0
    file_id: str | None = None
    # Set while a 7-day rescan continues over several batches: its lower date bound.
    since: int | None = None

    def to_dict(self) -> dict:
        return {"last_rowid": self.last_rowid, "file_id": self.file_id, "since": self.since}

    @classmethod
    def from_dict(cls, d: dict | None) -> MailCursor | None:
        if not d:
            return None
        since = d.get("since")
        return cls(int(d.get("last_rowid", 0)), d.get("file_id"), None if since is None else int(since))


@dataclass
class MailMessage:
    rowid: int
    account: str
    mailbox: str
    message_id: str  # Message-ID header, or a synthetic "nomsgid:<hash>" key (dedupe only)
    subject: str
    sender_address: str
    sender_name: str
    date_sent: int | None
    date_received: int | None
    emlx_path: str | None
    partial: bool = False
    missing_body: bool = False
    body_text: str | None = None
    attachments: list[dict] = field(default_factory=list)  # name, content_type, size
    # True when found by the Shelly re-check below the cursor (a label applied later): the caller
    # must not hold the cursor back for it; it stays findable until its key is seen.
    recheck: bool = False
    # Labelled Shelly but not a verified hand-off (sender not the owner, never seen before without
    # the label): reported as INBOX mail; its shelly: key is marked seen as well.
    shelly_unverified: bool = False


def is_shelly(m: MailMessage) -> bool:
    return (m.mailbox or "").casefold() == SHELLY.casefold()


def seen_key(m: MailMessage) -> str:
    """The dedupe key: the Message-ID, or `shelly:<Message-ID>` for a Shelly hand-off, so a
    message first seen in INBOX is reported once more when the owner labels it Shelly."""
    return SHELLY_KEY_PREFIX + m.message_id if is_shelly(m) else m.message_id


def seen_keys(m: MailMessage) -> list[str]:
    """Every key the caller records as seen for `m` (the last one is `seen_key(m)`). A hand-off
    also marks the plain Message-ID, so a rescan never reports it again as plain INBOX mail. An
    unverified Shelly message marks its shelly: key first, so it never becomes a hand-off later."""
    if is_shelly(m):
        return [m.message_id, seen_key(m)]
    if m.shelly_unverified:
        return [SHELLY_KEY_PREFIX + m.message_id, m.message_id]
    return [m.message_id]


def _owner_set(addresses: Iterable[str] | None) -> set[str]:
    src = OWNER_ADDRESSES if addresses is None else addresses
    return {a.strip().casefold() for a in src if isinstance(a, str) and a.strip()}


def verify_handoff(m: MailMessage, owners: set[str], seen: Container[str]) -> None:
    """Keep `m` a hand-off only when the owner sent it or it was seen first without the label;
    otherwise turn it into plain INBOX mail (in place)."""
    if not is_shelly(m):
        return
    if (m.sender_address or "").strip().casefold() in owners:
        return
    if m.message_id in seen and SHELLY_KEY_PREFIX + m.message_id not in seen:
        return  # seen earlier without the label, labelled later by the owner
    m.mailbox = "INBOX"
    m.shelly_unverified = True


@dataclass
class ScanResult:
    messages: list[MailMessage]
    cursor: MailCursor
    rescanned: bool
    has_more: bool
    newest_received: int | None  # newest date_received in the whole store (freshness)


# ---------------------------------------------------------------- parent side (the API)


def scan(
    allowed_accounts: Iterable[str],
    cursor: MailCursor | None,
    seen: Container[str] = (),
    *,
    mail_root: Path | str = DEFAULT_MAIL_ROOT,
    batch: int = DEFAULT_BATCH,
    timeout: float = SCAN_TIMEOUT_S,
    now: float | None = None,
    owner_addresses: Iterable[str] | None = None,
) -> ScanResult:
    """New messages above `cursor` in the allowlisted accounts' INBOX and Shelly mailboxes.

    `seen` holds Message-IDs already handled (used to dedupe a rescan). When it is ordered (a
    list or dict, newest first, as the lease sends it), the newest keys are the ones handed to the
    child. A first call (`cursor=None`) rescans the last 7 days. Call again while `has_more` is
    true. `owner_addresses`: the owner's own addresses (None = OWNER_ADDRESSES)."""
    accounts = sorted({a.strip() for a in allowed_accounts if a and a.strip()})
    if not accounts:
        raise MailStoreConfigError("no Mail accounts on the allowlist; refusing to read")
    owners = _owner_set(owner_addresses)
    seen_shelly: list[str] = []
    seen_recent: list[str] = []
    try:  # the child skips seen hand-offs and seen lookback hits before reading their bodies
        for k in seen:  # keep the first (= newest) keys of each kind
            if not isinstance(k, str):
                continue
            if k.startswith(SHELLY_KEY_PREFIX):
                if len(seen_shelly) < SEEN_SHELLY_MAX:
                    seen_shelly.append(k)
            elif len(seen_recent) < SEEN_RECENT_MAX:
                seen_recent.append(k)
    except TypeError:  # a Container that cannot be iterated: the parent dedupe below still holds
        seen_shelly, seen_recent = [], []
    request = {
        "op": "scan",
        "mail_root": str(mail_root),
        "accounts": accounts,
        "cursor": cursor.to_dict() if cursor else None,
        "batch": max(1, min(int(batch), 500)),
        "now": time.time() if now is None else now,
        "seen_shelly": seen_shelly,
        "seen_recent": seen_recent,
    }
    result = _call(request, timeout)
    msgs = [MailMessage(**m) for m in result["messages"]]
    for m in msgs:
        verify_handoff(m, owners, seen)
    # Dedupe on seen_key: against what the caller already handled, and within this batch. When
    # the same Message-ID is both plain and Shelly here (iCloud copies in INBOX and Shelly), only
    # the hand-off (or the unverified Shelly copy) is kept; it also marks the other key seen.
    handoffs = {m.message_id for m in msgs if is_shelly(m) and seen_key(m) not in seen}
    unverified = {m.message_id for m in msgs if m.shelly_unverified}
    out: list[MailMessage] = []
    batch_ids: set[str] = set()
    for m in msgs:
        k = seen_key(m)
        if k in seen or k in batch_ids:
            continue
        if not is_shelly(m) and m.message_id in handoffs:
            continue
        if not is_shelly(m) and not m.shelly_unverified and m.message_id in unverified:
            continue
        batch_ids.add(k)
        out.append(m)
    return ScanResult(
        messages=out,
        cursor=MailCursor.from_dict(result["cursor"]) or MailCursor(),
        rescanned=bool(result["rescanned"]),
        has_more=bool(result["has_more"]),
        newest_received=result["newest_received"],
    )


def save_attachments(
    emlx_path: str, dest_dir: Path | str, *, mail_root: Path | str = DEFAULT_MAIL_ROOT,
    timeout: float = SCAN_TIMEOUT_S, max_bytes: int | None = None, max_count: int | None = None,
) -> list[dict]:
    """Decode the attachments of one message into `dest_dir` (for the file pipeline).

    Returns name, content_type, size, inline and path per file. `emlx_path` must be inside the
    store. W21: a part over `max_bytes`, or past the first `max_count`, is NOT written; it is
    listed with `skipped` (the reason) and no `path`."""
    request = {
        "op": "attachments",
        "mail_root": str(mail_root),
        "emlx_path": str(emlx_path),
        "dest_dir": str(dest_dir),
        "max_bytes": max_bytes,
        "max_count": max_count,
    }
    return _call(request, timeout)


def _call(request: dict, timeout: float):
    reply = run_child(__name__, request, timeout)
    if reply.get("ok"):
        return reply["result"]
    code = reply.get("error", "error")
    detail = reply.get("detail", "")
    cls = _ERRORS.get(code, MailStoreError)
    if cls is MailStoreFormatChanged:
        raise MailStoreFormatChanged(f"Mail store format changed: {detail}")
    raise cls(detail or code, code)


def partial_action(first_seen: float, now: float | None = None) -> str:
    """For a partial or bodiless message: "retry" for up to an hour, then "fallback"
    (fetch the body with `harbor-mac mail body <id>`)."""
    now = time.time() if now is None else now
    return "retry" if now - first_seen < PARTIAL_RETRY_S else "fallback"


@dataclass
class FreshnessState:
    """Kept by the caller between ticks. `launched_at` is when we started Mail (once)."""

    launched_at: float | None = None


def launch_mail() -> None:
    """Start Mail in the background through LaunchServices (no AppleEvents, no TCC prompt)."""
    subprocess.run(
        ["/usr/bin/open", "-g", "-a", "Mail"], check=False, timeout=10, capture_output=True
    )


def check_freshness(
    newest_received: int | None,
    state: FreshnessState,
    *,
    now: float | None = None,
    launcher: Callable[[], None] = launch_mail,
    day_hours: tuple[int, int] = DAY_HOURS,
) -> str:
    """Decide what a stale store means. Returns one of:
    "fresh"    newest message is recent; the launch state is reset;
    "night"    stale, but outside the day hours (no mail expected); nothing done;
    "launched" stale in the daytime; Mail was started now (only once per stale period);
    "waiting"  started less than 30 min ago; give it time;
    "incident" still stale 30 min after the start; the caller raises an incident. Mail is not
               started again until the store has been fresh once."""
    now = time.time() if now is None else now
    if newest_received is not None and now - newest_received < STALE_AFTER_S:
        state.launched_at = None
        return "fresh"
    if state.launched_at is not None:
        return "waiting" if now - state.launched_at < RELAUNCH_GRACE_S else "incident"
    hour = time.localtime(now).tm_hour
    if not (day_hours[0] <= hour < day_hours[1]):
        return "night"
    launcher()
    state.launched_at = now
    return "launched"


# ---------------------------------------------------------------- child side (touches the store)


def _store_paths(mail_root: Path) -> tuple[Path, Path]:
    """(version dir, Envelope Index). Fails closed when Mail moved to another V<n> folder."""
    vdir = mail_root / STORE_VERSION
    index = vdir / "MailData" / "Envelope Index"
    if not index.is_file():
        others = sorted(p.name for p in mail_root.glob("V*") if re.fullmatch(r"V\d+", p.name))
        if others:
            raise MailStoreFormatChanged(
                f"expected {STORE_VERSION}, found {', '.join(others)}"
            )
        raise MailStoreUnavailable(f"no Mail store under {mail_root}")
    return vdir, index


def _connect(index: Path) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(str(index)) + "?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_S)
    except sqlite3.OperationalError as e:
        raise MailStoreUnavailable(f"cannot open the Mail store: {e}") from None


def check_schema(conn: sqlite3.Connection) -> set[str]:
    """Raise MailStoreFormatChanged unless every required table and column is present, and every
    optional table that exists has its columns. Returns the optional tables present."""
    problems = []
    present: set[str] = set()
    for table, cols in (*REQUIRED_COLUMNS.items(), *OPTIONAL_COLUMNS.items()):
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not have:
            if table in REQUIRED_COLUMNS:
                problems.append(f"table {table} missing")
            continue
        missing = sorted(cols - have)
        if missing:
            problems.append(f"{table} lacks {', '.join(missing)}")
        elif table in OPTIONAL_COLUMNS:
            present.add(table)
    if problems:
        raise MailStoreFormatChanged("; ".join(problems))
    return present


def parse_mailbox_url(url: str) -> tuple[str, str] | None:
    """`imap://<account id>/INBOX` -> (account id, "INBOX"). Path segments are URL-decoded."""
    try:
        u = urllib.parse.urlsplit(url or "")
    except ValueError:
        return None
    if not u.scheme or not u.netloc:
        return None
    path = urllib.parse.unquote(u.path.lstrip("/"))
    return (urllib.parse.unquote(u.netloc), path) if path else None


def _mailbox_allowed(name: str) -> bool:
    # IMAP's INBOX is case-insensitive; the optional Shelly label (never required, task 0063) is
    # matched case-insensitively too. Only top-level mailboxes: "Archive/INBOX" is not the inbox.
    return name.casefold() in {m.casefold() for m in ALLOWED_MAILBOXES}


def _file_id(index: Path) -> str:
    st = index.stat()
    return f"{st.st_dev}:{st.st_ino}"


def emlx_candidates(vdir: Path, account: str, mailbox: str, rowid: int) -> list[Path]:
    """Where Mail keeps message `rowid`: <account>/<mbox path>.mbox/<store uuid>/Data/<digits>/
    Messages/<rowid>[.partial].emlx, where <digits> are the digits of rowid // 1000 reversed
    (none below 1000). Returns the existing files, full ones first."""
    mbox = vdir / account
    for part in mailbox.split("/"):
        mbox = mbox / f"{part}.mbox"
    n = rowid // 1000
    digits = list(reversed(str(n))) if n else []
    found = []
    for data in sorted(mbox.glob("*/Data")):
        msgs = data.joinpath(*digits, "Messages") if digits else data / "Messages"
        for suffix in (".emlx", ".partial.emlx"):
            p = msgs / f"{rowid}{suffix}"
            if p.is_file():
                found.append(p)
    return found


def _read_emlx(path: Path) -> email.message.EmailMessage:
    """An .emlx file is: the message length in bytes on the first line, the RFC 822 message,
    then an XML property list with Mail's flags (ignored)."""
    raw = path.read_bytes()
    first, _, rest = raw.partition(b"\n")
    try:
        length = int(first.strip())
    except ValueError:
        raise MailStoreFormatChanged(f"unexpected .emlx header in {path.name}") from None
    return email.message_from_bytes(rest[:length], policy=email.policy.default)


def _body_and_attachments(msg: email.message.EmailMessage) -> tuple[str | None, list[dict]]:
    body = msg.get_body(preferencelist=("plain", "html"))
    text = None
    if body is not None:
        try:
            text = body.get_content()[:MAX_BODY_CHARS]
        except (LookupError, ValueError):
            text = None
    atts = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        atts.append(
            {
                "name": part.get_filename() or "",
                "content_type": part.get_content_type(),
                "size": len(payload),
            }
        )
    return text, atts


def _synthetic_id(row: tuple) -> str:
    key = "|".join(str(x) for x in row)
    return "nomsgid:" + hashlib.sha256(key.encode()).hexdigest()[:24]


_SELECT = (
    "SELECT m.ROWID, m.mailbox, m.date_sent, m.date_received, s.subject,"
    " a.address, a.comment, g.message_id_header"
    " FROM messages m"
    " LEFT JOIN subjects s ON s.ROWID = m.subject"
    " LEFT JOIN addresses a ON a.ROWID = m.sender"
    " LEFT JOIN message_global_data g ON g.ROWID = m.global_message_id"
)


def _message(
    vdir: Path, row: tuple, boxes: dict, stored_in: dict, labelled: dict, *, read_body: bool = True
) -> dict | None:
    """One selected row -> the message dict handed to the parent (reads its .emlx). With
    `read_body=False` (search, headers only) no file is looked up or opened: `emlx_path` is None,
    `missing_body` False and `body_text` None."""
    rowid, box, sent, received, subject, addr, name, msgid = row
    # The allowed mailbox the message counts as: its own (iCloud) or a label (Gmail). One
    # row per message, so INBOX + Shelly labels give one result; Shelly (hand-off) wins.
    member = ({box} & boxes.keys()) | labelled.get(rowid, set())
    if not member:
        return None  # cannot happen (the query selected it); never guess
    pick = sorted(member, key=lambda b: (boxes[b][1].casefold() != "shelly", b))[0]
    account, mailbox = boxes[pick]
    # The .emlx lives where the message is stored (All Mail for Gmail), not under the label.
    home = stored_in.get(box)
    files = emlx_candidates(vdir, home[0], home[1], rowid) if home and read_body else []
    m = {
        "rowid": rowid,
        "account": account,
        "mailbox": mailbox,
        "message_id": (msgid or "").strip(),
        "subject": subject or "",
        "sender_address": addr or "",
        "sender_name": name or "",
        "date_sent": sent,
        "date_received": received,
        "emlx_path": str(files[0]) if files else None,
        "partial": bool(files) and files[0].name.endswith(".partial.emlx"),
        "missing_body": read_body and not files,
        "body_text": None,
        "attachments": [],
    }
    parsed = None
    if files:
        try:
            parsed = _read_emlx(files[0])
        except (OSError, MailStoreFormatChanged):
            # One unreadable file (often mid-write) must not stop the watcher: treat it like
            # a missing body (retry, then the harbor-mac fallback).
            m["missing_body"] = True
    if parsed is not None:
        if not m["message_id"]:
            m["message_id"] = str(parsed.get("Message-ID", "") or "").strip()
        m["body_text"], m["attachments"] = _body_and_attachments(parsed)
    if not m["message_id"]:
        m["message_id"] = _synthetic_id((account, addr, sent, subject))
    return m


def _scan(req: dict) -> dict:
    mail_root = Path(req["mail_root"])
    vdir, index = _store_paths(mail_root)
    accounts = set(req["accounts"])
    if not accounts:
        raise MailStoreConfigError("empty allowlist")
    file_id = _file_id(index)
    cursor = MailCursor.from_dict(req.get("cursor"))
    conn = _connect(index)
    try:
        # One read transaction, so MAX(ROWID) and the message rows come from the same snapshot.
        conn.execute("BEGIN")
        has_labels = "labels" in check_schema(conn)
        # Allowed mailboxes are resolved in Python from their URLs (account id + name). Every
        # mailbox of an allowlisted account is kept in `stored_in` too: a Gmail message labelled
        # INBOX is stored under All Mail, and its .emlx sits there.
        boxes: dict[int, tuple[str, str]] = {}
        stored_in: dict[int, tuple[str, str]] = {}
        for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
            parsed = parse_mailbox_url(url)
            if parsed and parsed[0] in accounts:
                stored_in[rowid] = parsed
                if _mailbox_allowed(parsed[1]):
                    boxes[rowid] = parsed
        if not has_labels and any(
            name.casefold().startswith("[gmail]") for _, name in stored_in.values()
        ):
            # A Gmail account keeps INBOX/Shelly membership only in `labels`: without it the reader
            # would silently see no mail at all. Fail closed (review fix).
            raise MailStoreFormatChanged("allowlisted Gmail account but no labels table")
        max_rowid, newest = conn.execute(
            "SELECT MAX(ROWID), MAX(date_received) FROM messages"
        ).fetchone()
        max_rowid = max_rowid or 0
        # A cursor above the highest row id or a different store file means Mail rebuilt its
        # index (row ids are reassigned): rescan the last 7 days, deduped on Message-ID.
        rescan = (
            cursor is None or cursor.file_id != file_id or cursor.last_rowid > max_rowid
        )
        if rescan:
            start, since = 0, int(req["now"] - RESCAN_WINDOW_S)
        else:
            start, since = cursor.last_rowid, cursor.since  # since: a rescan still in progress
        rows = []
        recheck_rows = []
        lookback_rows: list = []
        labelled: dict[int, set[int]] = {}  # message row id -> allowed label mailboxes
        if boxes:
            marks = ",".join("?" * len(boxes))
            # Candidate row ids: stored directly in an allowed mailbox (index on messages
            # (mailbox, date_received), rowid range) UNION labelled with one (labels index on
            # mailbox_id / primary key, message_id range). Both legs are range seeks above the
            # cursor, so a normal 5-minute probe touches only the new rows.
            hits = f"SELECT ROWID FROM messages WHERE mailbox IN ({marks}) AND ROWID > ?"
            args: list = [*boxes, start]
            if has_labels:
                hits += (
                    " UNION SELECT message_id FROM labels"
                    f" WHERE mailbox_id IN ({marks}) AND message_id > ?"
                )
                args += [*boxes, start]
            sql = _SELECT + f" WHERE m.ROWID IN ({hits}) AND m.deleted = 0"
            if since is not None:
                sql += " AND m.date_received >= ?"
                args.append(since)
            sql += " ORDER BY m.ROWID LIMIT ?"
            args.append(int(req["batch"]) + 1)
            rows = conn.execute(sql, args).fetchall()
            shelly = [b for b, (_, name) in boxes.items() if name.casefold() == SHELLY.casefold()]
            if has_labels and shelly:
                # Shelly re-check: messages labelled Shelly in the last 30 days, whatever the
                # cursor (labels_mailbox_id_index seek; the label holds few rows). Newest first.
                recheck_rows = conn.execute(
                    _SELECT + " WHERE m.ROWID IN (SELECT message_id FROM labels WHERE mailbox_id IN"
                    f" ({','.join('?' * len(shelly))})) AND m.deleted = 0 AND m.date_received >= ?"
                    " ORDER BY m.date_received DESC LIMIT 500",
                    [*shelly, int(req["now"] - SHELLY_RECHECK_S)],
                ).fetchall()
            inbox = [b for b in boxes if b not in shelly]
            if has_labels and inbox and start > 0:
                # INBOX lookback (review fix): rows below the cursor whose INBOX label was written
                # after the probe passed them. Same index seeks as the re-check, 2 h window.
                lookback_rows = conn.execute(
                    _SELECT + " WHERE m.ROWID IN (SELECT message_id FROM labels WHERE mailbox_id IN"
                    f" ({','.join('?' * len(inbox))}) AND message_id <= ?) AND m.deleted = 0"
                    " AND m.date_received >= ? ORDER BY m.date_received DESC LIMIT 200",
                    [*inbox, start, int(req["now"] - INBOX_LOOKBACK_S)],
                ).fetchall()
            if has_labels and (rows or recheck_rows or lookback_rows):
                # Which allowed labels each returned message has (primary-key lookups).
                ids = sorted({r[0] for r in (*rows, *recheck_rows, *lookback_rows)})
                q = (
                    f"SELECT message_id, mailbox_id FROM labels WHERE message_id IN"
                    f" ({','.join('?' * len(ids))}) AND mailbox_id IN ({marks})"
                )
                for mid, box in conn.execute(q, [*ids, *boxes]):
                    labelled.setdefault(mid, set()).add(box)
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            raise MailStoreBusy(str(e)) from None
        if "no such" in str(e):
            raise MailStoreFormatChanged(str(e)) from None
        raise
    finally:
        conn.close()

    has_more = len(rows) > int(req["batch"])
    rows = rows[: int(req["batch"])]
    messages = []
    for row in rows:
        m = _message(vdir, row, boxes, stored_in, labelled)
        if m is not None:
            messages.append(m)
    # Shelly re-check hits not already in this batch and not yet handed off (key not seen):
    # only these have their .emlx read.
    in_batch = {r[0] for r in rows}
    seen_shelly = set(req.get("seen_shelly") or ())
    found = 0
    for row in recheck_rows:
        if found >= SHELLY_RECHECK_MAX:
            break
        if row[0] in in_batch:
            continue
        hdr = (row[7] or "").strip()
        if hdr and SHELLY_KEY_PREFIX + hdr in seen_shelly:
            continue
        m = _message(vdir, row, boxes, stored_in, labelled)
        if m is None or m["mailbox"].casefold() != SHELLY.casefold():
            continue
        if SHELLY_KEY_PREFIX + m["message_id"] in seen_shelly:
            continue
        m["recheck"] = True
        messages.append(m)
        found += 1
    # INBOX lookback hits: not in this batch, not already handed back above, not seen.
    handed = in_batch | {m["rowid"] for m in messages}
    seen_recent = set(req.get("seen_recent") or ())
    found = 0
    for row in lookback_rows:
        if found >= SHELLY_RECHECK_MAX:
            break
        if row[0] in handed:
            continue
        hdr = (row[7] or "").strip()
        if hdr and hdr in seen_recent:
            continue
        m = _message(vdir, row, boxes, stored_in, labelled)
        if m is None or m["mailbox"].casefold() == SHELLY.casefold():
            continue  # a Shelly-labelled one belongs to the Shelly re-check
        if m["message_id"] in seen_recent:
            continue
        m["recheck"] = True
        messages.append(m)
        found += 1
    # The new cursor moves past every row read (even ones the caller dedupes away). When the
    # batch is complete, every allowed row up to MAX(ROWID) of this snapshot has been seen, so the
    # cursor jumps to the top of the store and any rescan is over.
    if has_more:
        cur = {"last_rowid": rows[-1][0], "file_id": file_id, "since": since}
    else:
        cur = {"last_rowid": max(max_rowid, start), "file_id": file_id, "since": None}
    return {
        "messages": messages,
        "cursor": cur,
        "rescanned": rescan,
        "has_more": has_more,
        "newest_received": newest,
    }


# ---------------------------------------------------------------- Sent mail (task 0070, profile)
#
# The profile learning job reads what the owner himself wrote: messages in the Sent mailbox of an
# allowlisted account (Gmail: a `[Gmail]/Sent Mail` label row, the message stored under All Mail;
# iCloud-style: rows stored in `Sent Messages`), and only those FROM one of his own addresses
# (`owner_addresses`). Quoted replies, forwarded parts and signatures are stripped in the child, so
# the parent only ever holds his own words; nothing is stored (the caller pipes the text to a
# restricted session and keeps only the style observations). Recipient addresses never leave the
# child: only a short hash per recipient (to spread the sample) and an audience guess.

SENT_MAILBOXES = (
    "[Gmail]/Sent Mail",
    "[Gmail]/Enviados",
    "Sent Messages",
    "Sent",
    "Sent Mail",
    "Sent Items",
    "Enviados",
    "Elementos enviados",
)
SENT_TIMEOUT_S = 90.0  # a backfill reads a few hundred small .emlx files
SENT_MAX = 400
SENT_CANDIDATES = 5000  # newest rows considered (metadata only) before sampling
SENT_BODY_CHARS = 2500
SENT_PER_RECIPIENT = 4
WORK_DOMAINS = (SETTINGS.mail_work.split("@")[1].lower(),) if SETTINGS.mail_work else ()
_AUTO_SUBJECT = re.compile(
    r"^(invitation|updated invitation|accepted|declined|tentative|invitaci[oó]n|aceptad[oa]|rechazad[oa]"
    r"|automatic reply|respuesta autom[aá]tica|out of office)\b",
    re.I,
)
_FWD_SUBJECT = re.compile(r"^\s*(fwd?|rv|reenv(iado)?)\s*:", re.I)
_QUOTE_START = re.compile(
    r"^\s*(-{2,}\s*original message\s*-{2,}|-{2,}\s*mensaje original\s*-{2,}"
    r"|-{3,}\s*forwarded message\s*-{3,}|-{3,}\s*mensaje reenviado\s*-{3,}"
    r"|begin forwarded message:|inicio del mensaje reenviado:"
    r"|from:\s.+|de:\s.+|sent from my \w+|enviado desde mi \w+|get outlook for \w+)\s*$",
    re.I,
)
_ON_WROTE = re.compile(r"^\s*(on\s.{3,240}\swrote:|el\s.{3,240}\sescribi[oó]:)\s*$", re.I | re.S)
_ES_WORDS = frozenset(
    "de que el la los las por para con una es gracias hola saludos está pero como más muy también"
    " favor buen buenas días quedo pendiente nos vemos te les".split()
)
_EN_WORDS = frozenset(
    "the and to of is for with you that this thanks please will are have can let me know would"
    " could best regards hi hello".split()
)


@dataclass
class SentMessage:
    rowid: int
    account: str
    date: int | None  # date_received (epoch seconds): the learning cursor
    lang: str  # en | es | other (stop-word guess)
    audience: str  # work | personal (guess: a work sender address or a recipient in its domain)
    recipient_key: str  # sha256(first recipient)[:10]; the address itself never leaves the child
    n_to: int
    n_cc: int
    subject: str
    body: str  # his own text: quotes, forwards and signature stripped


@dataclass
class SentScan:
    messages: list[SentMessage]
    newest: int | None  # newest date_received among his sent messages after `since`
    candidates: int  # his sent messages after `since` (before sampling)
    skipped: int  # read but not usable (empty after stripping, forwards, auto replies, no body)
    sent_boxes: int  # Sent mailboxes found in the allowlisted accounts


def strip_quoted(text: str) -> str:
    """His own words from a sent message: everything from the first quote header ("On ... wrote:",
    "El ... escribió:", "From:", "-----Original Message-----", a forwarded block) on is cut, lines
    starting with ">" are dropped, and so is the signature after a "-- " line."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.rstrip() == "--" or ln == "-- ":
            break
        if _QUOTE_START.match(ln):
            break
        if re.match(r"^\s*(on|el)\s", ln, re.I):
            # "On Mon, Oct 27, 2026 at 10:00 AM Ann <a@x>\nwrote:" wraps over up to three lines
            joined = " ".join(x.strip() for x in lines[i : i + 3])
            m = re.search(r"\s(wrote|escribi[oó])\s*:", joined, re.I)
            if m and _ON_WROTE.match(joined[: m.end()]):
                break
        if not ln.lstrip().startswith(">"):
            out.append(ln.rstrip())
        i += 1
    text = "\n".join(out).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def html_to_text(html: str) -> str:
    import html as _html

    t = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", "", html or "")
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", "", t)
    return _html.unescape(t)


def guess_lang(text: str) -> str:
    words = re.findall(r"[a-záéíóúñü]+", (text or "").lower())
    es = sum(1 for w in words if w in _ES_WORDS)
    en = sum(1 for w in words if w in _EN_WORDS)
    if es == en:
        return "other"
    return "es" if es > en else "en"


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].casefold() if "@" in addr else ""


def scan_sent(
    allowed_accounts: Iterable[str],
    since: int | None,
    *,
    owner_addresses: Iterable[str] | None = None,
    limit: int = SENT_MAX,
    per_recipient: int = SENT_PER_RECIPIENT,
    mail_root: Path | str = DEFAULT_MAIL_ROOT,
    timeout: float = SENT_TIMEOUT_S,
) -> SentScan:
    """The owner's own sent messages after `since` (epoch seconds; None = all), at most `limit`,
    sampled across time, recipients (at most `per_recipient` each) and languages. Read-only, in a
    child process. Only messages FROM `owner_addresses` count; an empty allowlist is refused."""
    accounts = sorted({a.strip() for a in allowed_accounts if a and a.strip()})
    if not accounts:
        raise MailStoreConfigError("no Mail accounts on the allowlist; refusing to read")
    owners = sorted(_owner_set(owner_addresses))
    if not owners:
        raise MailStoreConfigError("no owner addresses; refusing to read Sent mail")
    request = {
        "op": "sent",
        "mail_root": str(mail_root),
        "accounts": accounts,
        "owners": owners,
        "since": None if since is None else int(since),
        "limit": max(1, min(int(limit), SENT_MAX)),
        "per_recipient": max(1, int(per_recipient)),
    }
    r = _call(request, timeout)
    return SentScan(
        messages=[SentMessage(**m) for m in r["messages"]],
        newest=r["newest"],
        candidates=int(r["candidates"]),
        skipped=int(r["skipped"]),
        sent_boxes=int(r["sent_boxes"]),
    )


def _is_sent_box(name: str) -> bool:
    return name.casefold() in {m.casefold() for m in SENT_MAILBOXES}


def _spread(rows: list, n: int) -> list:
    """`n` rows evenly spaced over `rows` (newest first): the sample covers the whole period."""
    if len(rows) <= n:
        return list(rows)
    step = len(rows) / n
    return [rows[int(i * step)] for i in range(n)]


def _sent(req: dict) -> dict:
    mail_root = Path(req["mail_root"])
    vdir, index = _store_paths(mail_root)
    accounts = set(req["accounts"])
    owners = {o.casefold() for o in req["owners"]}
    if not accounts or not owners:
        raise MailStoreConfigError("empty allowlist or owner list")
    conn = _connect(index)
    try:
        conn.execute("BEGIN")
        has_labels = "labels" in check_schema(conn)
        sent: dict[int, tuple[str, str]] = {}
        stored_in: dict[int, tuple[str, str]] = {}
        for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
            parsed = parse_mailbox_url(url)
            if parsed and parsed[0] in accounts:
                stored_in[rowid] = parsed
                if _is_sent_box(parsed[1]):
                    sent[rowid] = parsed
        if not has_labels and any(n.casefold().startswith("[gmail]") for _, n in stored_in.values()):
            raise MailStoreFormatChanged("allowlisted Gmail account but no labels table")
        rows: list = []
        if sent:
            marks = ",".join("?" * len(sent))
            hits = f"SELECT ROWID FROM messages WHERE mailbox IN ({marks})"
            args: list = [*sent]
            if has_labels:
                hits += f" UNION SELECT message_id FROM labels WHERE mailbox_id IN ({marks})"
                args += [*sent]
            sql = _SELECT + f" WHERE m.ROWID IN ({hits}) AND m.deleted = 0"
            if req.get("since") is not None:
                sql += " AND m.date_received > ?"
                args.append(int(req["since"]))
            sql += " ORDER BY m.date_received DESC LIMIT ?"
            args.append(SENT_CANDIDATES)
            rows = conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            raise MailStoreBusy(str(e)) from None
        if "no such" in str(e):
            raise MailStoreFormatChanged(str(e)) from None
        raise
    finally:
        conn.close()

    # only what he sent himself (a Sent copy of someone else's message, e.g. a delegate, is skipped)
    mine = [r for r in rows if (r[5] or "").strip().casefold() in owners]
    newest = max((r[3] for r in mine if r[3] is not None), default=None)
    limit, cap = int(req["limit"]), int(req["per_recipient"])
    picked = _spread(mine, limit * 2)  # read at most twice the target, spread over the period
    by_lang: dict[str, list[dict]] = {}
    skipped = 0
    for row in picked:
        rowid, box, _sent_at, received, subject, addr, _name, _msgid = row
        home = stored_in.get(box)
        files = emlx_candidates(vdir, home[0], home[1], rowid) if home else []
        if not files or files[0].name.endswith(".partial.emlx"):
            skipped += 1
            continue
        subj = (subject or "").strip()
        if _AUTO_SUBJECT.match(subj):
            skipped += 1
            continue
        try:
            msg = _read_emlx(files[0])
        except (OSError, MailStoreFormatChanged):
            skipped += 1
            continue
        part = msg.get_body(preferencelist=("plain", "html"))
        try:
            raw = part.get_content() if part is not None else ""
        except (LookupError, ValueError):
            raw = ""
        if part is not None and part.get_content_type() == "text/html":
            raw = html_to_text(raw)
        body = strip_quoted(raw)[:SENT_BODY_CHARS]
        if len(body) < 2 or (_FWD_SUBJECT.match(subj) and len(body) < 40):
            skipped += 1
            continue
        tos = [a.casefold() for _, a in email.utils.getaddresses(msg.get_all("To", [])) if a]
        ccs = [a for _, a in email.utils.getaddresses(msg.get_all("Cc", [])) if a]
        first = tos[0] if tos else ""
        sender_dom = _domain((addr or "").casefold())
        work = sender_dom in WORK_DOMAINS or any(
            _domain(t) == sender_dom and sender_dom not in ("gmail.com", "icloud.com") for t in tos
        )
        lang = guess_lang(body)
        by_lang.setdefault(lang, []).append(
            {
                "rowid": rowid,
                "account": stored_in[box][0] if box in stored_in else "",
                "date": received,
                "lang": lang,
                "audience": "work" if work else "personal",
                "recipient_key": hashlib.sha256(first.encode()).hexdigest()[:10],
                "n_to": len(tos),
                "n_cc": len(ccs),
                "subject": subj[:200],
                "body": body,
            }
        )
    # round robin over languages (newest first in each), at most `cap` per recipient
    per: dict[str, int] = {}
    out: list[dict] = []
    queues = [by_lang[k] for k in sorted(by_lang)]
    while len(out) < limit and any(queues):
        for q in queues:
            while q:
                m = q.pop(0)
                if per.get(m["recipient_key"], 0) >= cap:
                    continue
                per[m["recipient_key"]] = per.get(m["recipient_key"], 0) + 1
                out.append(m)
                break
            if len(out) >= limit:
                break
    return {
        "messages": out,
        "newest": newest,
        "candidates": len(mine),
        "skipped": skipped,
        "sent_boxes": len(sent),
    }


# ---------------------------------------------------------------- Search (task 0105 L1)
#
# `scan` reads only the last 7 days (it follows new mail). `search` looks further back, up to
# SEARCH_MAX_DAYS, for callers that name what they want: a sender (address, "@domain" or a name
# word), subject words or a free-text query. Same store rules as `scan`: allowlisted accounts only,
# `mode=ro`, the child process with a hard timeout, nothing written. Mailboxes: INBOX and the
# optional Shelly label, as `scan`; `include_archive=True` adds the other mailboxes of the same
# accounts (Gmail All Mail, Archive, folders) but never Trash, Junk/Spam, Drafts or Sent
# (SEARCH_EXCLUDED). Headers only by default (no .emlx is opened); `with_body=True` reads the
# bodies of the hits (at most SEARCH_BODY_MAX per call).
#
# Bounded three ways: the date window (since >= now - 400 days), `limit` (1-500 hits per call) and
# the time budget: the child stops a little before `timeout` and hands back what it found with
# `timed_out=True` and a cursor, so a big backfill continues on the next call instead of failing.
# Pages: rows are walked in ROWID order (`order="newest"` descending, `"oldest"` ascending); the
# result's `cursor` is the last ROWID examined, passed back as `cursor=` for the next page; None =
# the window is done. Message-IDs are deduped within one call; a caller paging a long backfill
# dedupes across pages on `message_id`. Subjects and sender names are T3 (written by others).

SEARCH_MAX_DAYS = 400
SEARCH_MAX_RESULTS = 500
SEARCH_BODY_MAX = 50  # with_body: bodies read per call
SEARCH_TIMEOUT_S = 30.0
SEARCH_MARGIN_S = 3.0  # the child stops this long before the parent's hard timeout
SEARCH_MAX_TERMS = 20
SEARCH_MAX_TERM = 200
# Never searched, whatever include_archive says (compared case-insensitively on the leaf name).
SEARCH_EXCLUDED = frozenset(
    {
        "trash", "bin", "deleted messages", "deleted items", "papelera",
        "junk", "junk e-mail", "junk email", "spam", "correo no deseado",
        "drafts", "borradores",
        *(n.casefold().split("/")[-1] for n in SENT_MAILBOXES),
    }
)


@dataclass
class SearchResult:
    messages: list[MailMessage]
    cursor: int | None  # pass back as `cursor=` for the next page; None = nothing left
    has_more: bool
    timed_out: bool  # stopped at the time budget; has_more is True, continue from `cursor`
    examined: int  # rows in the window looked at (matched or not)


def _clean_terms(v: Iterable[str] | str | None, what: str) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    out = [" ".join(str(x).split())[:SEARCH_MAX_TERM] for x in v if isinstance(x, str) and x.strip()]
    if len(out) > SEARCH_MAX_TERMS:
        raise ValueError(f"{what}: at most {SEARCH_MAX_TERMS}")
    return out


def search(
    person: str,
    scope: str,
    allowed_accounts: Iterable[str],
    *,
    since: float,
    until: float | None = None,
    senders: Iterable[str] = (),
    subject_words: Iterable[str] = (),
    query: str = "",
    match: str = "any",
    limit: int = 100,
    cursor: int | None = None,
    order: str = "newest",
    include_archive: bool = False,
    with_body: bool = False,
    mail_root: Path | str = DEFAULT_MAIL_ROOT,
    timeout: float = SEARCH_TIMEOUT_S,
    now: float | None = None,
) -> SearchResult:
    """Messages received in [since, until) in the allowlisted accounts that match the filters.

    person, scope: whose mail; only the accounts' owner in his own scope may search
    (`access.owns_accounts`; anything else raises MailStoreConfigError "refused").
    senders: "a@b.com" (exact address), "@b.com" (that domain and its subdomains) or a name word
    (in the display name or the address). subject_words: words in the subject. Accents and case
    are ignored. match="any": a sender OR a subject word matches; "all": the sender (if any given)
    AND every subject word. query: free text in subject, address or name, ANDed with the rest.
    A window older than 7 days needs at least one filter (never the whole mailbox).
    Raises ValueError for bad arguments, MailStore* like `scan`, ConnectorTimeout past `timeout`.
    """
    from agent_harbor.awareness import access  # lazy: the child never needs it

    if not access.owns_accounts(person, scope):
        raise MailStoreConfigError(f"refused: mail is searched only for its owner ({scope})")
    accounts = sorted({a.strip() for a in allowed_accounts if a and a.strip()})
    if not accounts:
        raise MailStoreConfigError("no Mail accounts on the allowlist; refusing to read")
    now = time.time() if now is None else float(now)
    until = now + 86400 if until is None else float(until)
    since = float(since)
    if since < now - SEARCH_MAX_DAYS * 86400 - 60:
        raise ValueError(f"since: at most {SEARCH_MAX_DAYS} days back")
    if until <= since:
        raise ValueError("until must be after since")
    snd = [s.casefold() for s in _clean_terms(senders, "senders")]
    words = _clean_terms(subject_words, "subject_words")
    q = " ".join(str(query or "").split())[:SEARCH_MAX_TERM]
    if since < now - RESCAN_WINDOW_S and not (snd or words or q):
        raise ValueError("a search older than 7 days needs a sender, subject word or query")
    if match not in ("any", "all"):
        raise ValueError("match: any or all")
    if order not in ("newest", "oldest"):
        raise ValueError("order: newest or oldest")
    cap = SEARCH_BODY_MAX if with_body else SEARCH_MAX_RESULTS
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= cap:
        raise ValueError(f"limit: 1-{cap}")
    if cursor is not None and (not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0):
        raise ValueError("cursor: a ROWID from an earlier result")
    timeout = float(timeout)
    request = {
        "op": "search",
        "mail_root": str(mail_root),
        "accounts": accounts,
        "since": int(since),
        "until": int(until),
        "senders": snd,
        "subject_words": words,
        "query": q,
        "match": match,
        "limit": limit,
        "cursor": cursor,
        "order": order,
        "include_archive": bool(include_archive),
        "with_body": bool(with_body),
        # the child's own stop: a little before the hard kill, so a slow store gives a partial page
        "budget_s": timeout - SEARCH_MARGIN_S if timeout > 2 * SEARCH_MARGIN_S else timeout * 0.5,
    }
    result = _call(request, timeout)
    return SearchResult(
        messages=[MailMessage(**m) for m in result["messages"]],
        cursor=result["cursor"],
        has_more=bool(result["has_more"]),
        timed_out=bool(result["timed_out"]),
        examined=int(result["examined"]),
    )


def _fold(s: str | None) -> str:
    """Case and accents ignored: 'Reservación' -> 'reservacion'."""
    t = unicodedata.normalize("NFKD", s or "")
    return " ".join("".join(ch for ch in t if not unicodedata.combining(ch)).casefold().split())


def _sender_matches(term: str, addr: str, name: str) -> bool:
    if term.startswith("@"):
        dom = term[1:]
        return bool(dom) and (addr.endswith(term) or addr.endswith("." + dom))
    if "@" in term:
        return addr == term
    t = _fold(term)
    return bool(t) and (t in name or term in addr)


def _search_match(row: tuple, req: dict) -> bool:
    _, _, _, _, subject, addr, name, _ = row
    addr = (addr or "").strip().casefold()
    fname, fsubj = _fold(name), _fold(subject)
    snd, words = req["senders"], [_fold(w) for w in req["subject_words"]]
    s_ok = any(_sender_matches(t, addr, fname) for t in snd)
    if req["match"] == "all":
        ok = (not snd or s_ok) and all(w in fsubj for w in words)
    elif snd or words:
        ok = s_ok or any(w and w in fsubj for w in words)
    else:
        ok = True
    q = _fold(req["query"])
    return ok and (not q or q in f"{fsubj} {addr} {fname}")


def _search_excluded(name: str) -> bool:
    return name.casefold().split("/")[-1] in SEARCH_EXCLUDED


def _search(req: dict) -> dict:
    deadline = time.monotonic() + float(req["budget_s"])
    vdir, index = _store_paths(Path(req["mail_root"]))
    accounts = set(req["accounts"])
    if not accounts:
        raise MailStoreConfigError("empty allowlist")
    newest_first = req["order"] == "newest"
    conn = _connect(index)
    matched: list[tuple] = []
    examined, last, timed_out, has_more = 0, None, False, False
    try:
        conn.execute("BEGIN")
        has_labels = "labels" in check_schema(conn)
        boxes: dict[int, tuple[str, str]] = {}  # INBOX / Shelly (as scan)
        archive: dict[int, tuple[str, str]] = {}  # other mailboxes, only with include_archive
        excluded: list[int] = []  # Trash, Junk, Drafts, Sent of the allowlisted accounts
        stored_in: dict[int, tuple[str, str]] = {}
        for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
            parsed = parse_mailbox_url(url)
            if not parsed or parsed[0] not in accounts:
                continue
            stored_in[rowid] = parsed
            if _mailbox_allowed(parsed[1]):
                boxes[rowid] = parsed
            elif _search_excluded(parsed[1]):
                excluded.append(rowid)
            elif req["include_archive"]:
                archive[rowid] = parsed
        if not has_labels and any(n.casefold().startswith("[gmail]") for _, n in stored_in.values()):
            raise MailStoreFormatChanged("allowlisted Gmail account but no labels table")
        if not boxes and not archive:
            return {"messages": [], "cursor": None, "has_more": False, "timed_out": False, "examined": 0}
        stored = [*boxes, *archive]
        hits = f"SELECT ROWID FROM messages WHERE mailbox IN ({','.join('?' * len(stored))})"
        args: list = [*stored]
        if has_labels and boxes:
            hits += f" UNION SELECT message_id FROM labels WHERE mailbox_id IN ({','.join('?' * len(boxes))})"
            args += [*boxes]
        sql = _SELECT + f" WHERE m.ROWID IN ({hits}) AND m.deleted = 0"
        sql += " AND m.date_received >= ? AND m.date_received < ?"
        args += [int(req["since"]), int(req["until"])]
        if has_labels and archive and excluded:
            # A Gmail message in Trash/Spam keeps its All Mail row: its label says where it is.
            sql += (
                " AND m.ROWID NOT IN (SELECT message_id FROM labels WHERE mailbox_id IN"
                f" ({','.join('?' * len(excluded))}))"
            )
            args += excluded
        if req.get("cursor") is not None:
            sql += " AND m.ROWID < ?" if newest_first else " AND m.ROWID > ?"
            args.append(int(req["cursor"]))
        sql += " ORDER BY m.ROWID " + ("DESC" if newest_first else "ASC")
        limit = int(req["limit"])
        ids: set[str] = set()
        cur = conn.execute(sql, args)
        while True:
            if time.monotonic() > deadline:
                timed_out = has_more = True
                break
            row = cur.fetchone()
            if row is None:
                break
            if not _search_match(row, req):
                examined, last = examined + 1, row[0]
                continue
            hdr = (row[7] or "").strip()
            if hdr and hdr in ids:  # an iCloud copy of the same message in another mailbox
                examined, last = examined + 1, row[0]
                continue
            if len(matched) >= limit:
                has_more = True  # one more hit exists past the page; it is not consumed
                break
            examined, last = examined + 1, row[0]
            if hdr:
                ids.add(hdr)
            matched.append(row)
        labelled: dict[int, set[int]] = {}
        if has_labels and boxes and matched:
            q = (
                "SELECT message_id, mailbox_id FROM labels WHERE message_id IN"
                f" ({','.join('?' * len(matched))}) AND mailbox_id IN ({','.join('?' * len(boxes))})"
            )
            for mid, box in conn.execute(q, [*(r[0] for r in matched), *boxes]):
                labelled.setdefault(mid, set()).add(box)
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            raise MailStoreBusy(str(e)) from None
        if "no such" in str(e):
            raise MailStoreFormatChanged(str(e)) from None
        raise
    finally:
        conn.close()
    messages = []
    for row in matched:
        rowid, box = row[0], row[1]
        in_inbox = ({box} & boxes.keys()) | labelled.get(rowid, set())
        # INBOX / Shelly membership wins (it names the mailbox shown); else the archive folder.
        m = _message(
            vdir, row, boxes if in_inbox else archive, stored_in, labelled if in_inbox else {},
            read_body=bool(req["with_body"]),
        )
        if m is not None:
            messages.append(m)
    return {
        "messages": messages,
        # a timeout before the first row keeps the caller's cursor (no progress, no rewind)
        "cursor": (last if last is not None else req.get("cursor")) if has_more else None,
        "has_more": has_more,
        "timed_out": timed_out,
        "examined": examined,
    }


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]+")


def _attachments(req: dict) -> list[dict]:
    mail_root = Path(req["mail_root"]).resolve()
    path = Path(req["emlx_path"]).resolve()
    if mail_root not in path.parents or not path.name.endswith(".emlx"):
        raise MailStoreConfigError("emlx path is outside the Mail store")
    dest = Path(req["dest_dir"])
    if not dest.is_absolute() or not dest.is_dir():
        raise MailStoreConfigError("dest_dir must be an existing absolute directory")
    out = []
    max_bytes, max_count = req.get("max_bytes"), req.get("max_count")
    for i, part in enumerate(_read_emlx(path).iter_attachments()):
        payload = part.get_payload(decode=True) or b""
        info = {
            "name": part.get_filename() or "",
            "content_type": part.get_content_type(),
            "size": len(payload),
            "inline": part.get_content_disposition() == "inline",
        }
        # W21 caps: nothing over the limit is ever written to disk
        if max_count is not None and i >= int(max_count):
            out.append({**info, "skipped": "too many attachments in one email"})
            continue
        if max_bytes is not None and len(payload) > int(max_bytes):
            out.append({**info, "skipped": "too large"})
            continue
        # Never trust the sender's file name for a path: keep a cleaned base name, numbered.
        base = _SAFE_NAME.sub("_", os.path.basename(part.get_filename() or "")).strip(" .")
        target = dest / f"{i:02d}-{base or 'attachment'}"[:200]
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        out.append({**info, "path": str(target)})
    return out


if __name__ == "__main__":
    child_main(
        {"scan": _scan, "attachments": _attachments, "sent": _sent, "search": _search},
        errors=(MailStoreError,),
    )
