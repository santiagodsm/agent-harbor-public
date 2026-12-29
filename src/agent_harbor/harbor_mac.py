"""harbor-mac 1.5 payloads, their hashes, and the installed helper's version (task 0104 H1,
NIGHT_HANDOFF_2026-10-29 items 2 and 3; the design notes).

The helper (tools/harbor-mac/Sources/actions.swift) binds `mail delete` and `messages send` to an
approval whose payload hash must equal its own hash of the exact request. This module computes
the same hashes byte for byte (tests/test_harbor_mac.py checks 20 payloads per action against the
built helper) and applies the same input rules, so a payload Python accepts is one the helper
accepts, and a card shows exactly what will be acted on.

Payloads (canonical JSON = json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False),
hash = sha256 hex of its UTF-8 bytes; the same encoder as `mail send`):

    mail.junk | mail.unjunk | mail.delete   {"action", "message_id", "account"}
    mail.block | mail.unblock               {"action", "address"}         (address lowercased)
    messages.send                           {"action", "to", "chat", "service", "body"}

Helper argument shapes (JSON on stdin with `--input -`, keys = option names), for callers going
through `worker.engine_email.HarborMac.call(group, cmd, params)`:

    mail junk|unjunk     {"message-id": ID[, "account": A]}
    mail delete          {"message-id": ID[, "account": A]}, extra=["--approval", X]
    mail block           {"address": A[, "account": A]}       (account = whose Junk the rule uses)
    mail unblock         {"address": A}
    mail action-hash     {"action": "junk"|..., "message-id"|"address", ...}
    messages status      {}
    messages hash|send   {"to"|"chat", "service", "body"}     (send: extra=["--approval", X])

Version: read from the Info.plist build.sh embeds in the binary (`__TEXT,__info_plist`), never by
running it (the A2c pattern, awareness.list_routing.helper_version). `too_old()` answers the exit-3
`helper_too_old` JSON for a 1.5 command when the installed helper is older, so callers see "not set
up" (needs_setup) instead of a usage error until the morning swap.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat as S
from pathlib import Path

MIN_ACTIONS_VERSION = (1, 5, 0)
MESSAGES_SEND = "messages.send"
MAIL_DELETE = "mail.delete"
MOVE_ACTIONS = ("mail.junk", "mail.unjunk", "mail.delete")
BLOCK_ACTIONS = ("mail.block", "mail.unblock")
SERVICES = ("iMessage", "SMS", "RCS")
BLOCK_RULE_PREFIX = "Agent Harbor block: "
MAX_TEXT_BODY = 1000
MAX_MESSAGE_ID = 995
MAX_ACCOUNT_NAME = 100

# (group, cmd) first available in 1.5.0
COMMANDS_1_5: frozenset[tuple[str, str]] = frozenset(
    {
        ("mail", "junk"),
        ("mail", "unjunk"),
        ("mail", "delete"),
        ("mail", "block"),
        ("mail", "unblock"),
        ("mail", "action-hash"),
        ("messages", "status"),
        ("messages", "hash"),
        ("messages", "send"),
        ("setup", "messages"),
    }
)


class PayloadError(ValueError):
    """An input the helper would refuse. `kind` is "usage" (exit 2) or "refused" (exit 4);
    `error` is the helper's error code for refusals ("recipient_short_code", "body_too_long")."""

    def __init__(self, kind: str, error: str, message: str = ""):
        super().__init__(message or error)
        self.kind, self.error = kind, error


def _usage(message: str) -> PayloadError:
    return PayloadError("usage", "usage", message)


# ---- canonical JSON and hashes --------------------------------------------------------------------


def canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_hash(obj: dict) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


# ---- pure checks (identical to actions.swift / main.swift) ----------------------------------------

_EMAIL_BAD = set(' <>,;:"()[]\\')


def _has_control(s: str, allow_newline: bool = False) -> bool:
    for ch in s:
        o = ord(ch)
        if o < 0x20 or o == 0x7F:
            if allow_newline and ch == "\n":
                continue
            return True
    return False


def is_email(s: str) -> bool:
    """main.swift isEmail: ASCII only, at most 254, no control/space/specials, one @, a dotted
    domain without leading, trailing or double dots."""
    if not s.isascii() or len(s) > 254 or _has_control(s):
        return False
    if any(c in _EMAIL_BAD or c.isspace() for c in s):
        return False
    parts = s.split("@")
    if len(parts) != 2 or not parts[0]:
        return False
    d = parts[1]
    return "." in d and not d.startswith(".") and not d.endswith(".") and ".." not in d


def normalize_message_id(raw: str) -> str:
    """The Message-ID as Mail stores it: one surrounding pair of angle brackets removed, then
    1-995 printable ASCII characters without spaces or angle brackets."""
    s = raw
    if len(s) >= 2 and s[0] == "<" and s[-1] == ">":
        s = s[1:-1]
    if not 1 <= len(s) <= MAX_MESSAGE_ID or any(not (0x21 <= ord(c) <= 0x7E) or c in "<>" for c in s):
        raise _usage("message id must be a Message-ID (1-995 printable ASCII characters)")
    return s


def _account(account) -> str:
    if account is None:
        return ""
    if not isinstance(account, str):
        raise _usage("account must be a string")
    if len(account) > MAX_ACCOUNT_NAME or _has_control(account) or "\u2028" in account or "\u2029" in account:
        # line separators too: the helper echoes the name on its one JSON line
        raise _usage("account is longer than 100 characters or has control characters or line separators")
    return account


def is_e164(s: str) -> bool:
    return 9 <= len(s) <= 16 and s[0] == "+" and "1" <= s[1] <= "9" and all("0" <= c <= "9" for c in s[1:])


def is_short_code(s: str) -> bool:
    if not s or any(not ("0" <= c <= "9" or c in " -") for c in s):
        return False
    return 1 <= sum(c.isdigit() for c in s) <= 8


_GROUP = re.compile(r"(?:iMessage|SMS|RCS|any);\+;[A-Za-z0-9._-]{1,128}")


def is_group_chat(s: str) -> bool:
    return _GROUP.fullmatch(s) is not None


def _action(action: str) -> str:
    full = action if action.startswith("mail.") else "mail." + action
    if full not in MOVE_ACTIONS + BLOCK_ACTIONS:
        raise _usage("action must be junk, unjunk, delete, block or unblock")
    return full


# ---- payloads -------------------------------------------------------------------------------------


def mail_action_payload(action: str, *, message_id: str = "", account: str = "", address: str = "") -> dict:
    """The canonical object for a mail action (junk, unjunk, delete by Message-ID; block,
    unblock by address). Raises PayloadError for what the helper would refuse."""
    a = _action(action)
    if a in BLOCK_ACTIONS:
        if message_id or account:
            raise _usage("block / unblock take an address only")
        addr = (address or "").lower()
        if not is_email(addr):
            raise _usage("address is not an email address")
        return {"action": a, "address": addr}
    if address:
        raise _usage("junk / unjunk / delete take a message id [and account]")
    return {"action": a, "message_id": normalize_message_id(message_id or ""), "account": _account(account)}


def mail_action_hash(action: str, **kw) -> str:
    return payload_hash(mail_action_payload(action, **kw))


def block_rule_name(address: str) -> str:
    """The exact Mail rule name `mail block` creates and `mail unblock` removes."""
    return BLOCK_RULE_PREFIX + mail_action_payload("block", address=address)["address"]


def messages_payload(*, to: str = "", chat: str = "", service: str, body: str) -> dict:
    """The canonical `messages.send` object (design 5.1). Exactly one of `to` (E.164 or email,
    never a short code) and `chat` (a group guid); service iMessage, SMS or RCS; body 1-1,000
    characters (Unicode scalars), not blank, no control characters but new lines."""
    to, chat = to or "", chat or ""
    if bool(to) == bool(chat):
        raise _usage("exactly one of to and chat")
    if to:
        if is_short_code(to):
            raise PayloadError("refused", "recipient_short_code", "short codes are never texted")
        if not (is_e164(to) or is_email(to)):
            raise _usage("to must be an E.164 number (+ and 8-15 digits) or an email address")
    elif not is_group_chat(chat):
        raise _usage("chat must be a group chat guid (<service>;+;<id>)")
    if service not in SERVICES:
        raise _usage("service must be iMessage, SMS or RCS")
    if not isinstance(body, str):
        raise _usage("body must be a string")
    if len(body) > MAX_TEXT_BODY:
        raise PayloadError("refused", "body_too_long", f"body is longer than {MAX_TEXT_BODY} characters")
    if not body.strip(" \t\n\r\x0b\x0c\u0085                 　"):
        raise _usage("body is empty")
    if _has_control(body, allow_newline=True):
        raise _usage("body contains control characters (only new lines are allowed)")
    return {"action": MESSAGES_SEND, "to": to, "chat": chat, "service": service, "body": body}


def messages_hash(**kw) -> str:
    return payload_hash(messages_payload(**kw))


# ---- installed version, read from the binary (never run) ------------------------------------------

_PLIST_VERSION = re.compile(
    rb"<key>CFBundleShortVersionString</key>\s*<string>([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})</string>"
)
_CACHE: dict[str, tuple] = {}


def helper_path(home) -> Path:
    return Path(home) / "libexec" / "harbor-mac"


def helper_version(path) -> tuple[int, int, int] | None:
    """The version in the Info.plist embedded in the binary (what `harbor-mac version` prints),
    or None for a missing, non-regular or plist-less file. Cached per (inode, size, mtime)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not S.S_ISREG(st.st_mode) or st.st_size > 64 * 1024 * 1024:
        return None
    sig = (st.st_ino, st.st_size, st.st_mtime_ns)
    hit = _CACHE.get(str(path))
    if hit and hit[0] == sig:
        return hit[1]
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    m = _PLIST_VERSION.search(data)
    ver = (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    _CACHE[str(path)] = (sig, ver)
    return ver


def _fmt(v) -> str:
    return ".".join(map(str, v)) if v else "unknown"


# The helper this code ships (tools/harbor-mac VERSION in main.swift and Info.plist; a test keeps
# them equal). What the next helper swap installs, so "needs helper <this>" is the plain answer
# when an older helper lacks a command (task 0121).
SHIPPED_VERSION = (1, 6, 1)  # 0143: Messages script fix


def short_version(v) -> str:
    """(1, 6, 0) -> "1.6"; (1, 6, 1) -> "1.6.1"."""
    return ".".join(map(str, v[:2] if len(v) > 2 and not v[2] else v)) if v else "unknown"


# 1.6.0 (task 0120 S1b): `cal create --alarms` (alerts as minutes before the start). An older
# helper refuses the unknown option (usage error), so callers drop the alarms instead.
ALARMS_VERSION = (1, 6, 0)


def supports_alarms(path) -> bool:
    """True when the installed helper (read from its Info.plist, never run) takes --alarms."""
    v = helper_version(path)
    return v is not None and v >= ALARMS_VERSION


def too_old(path, group: str, cmd: str) -> dict | None:
    """None when the installed helper can run `group cmd`; otherwise the exit-3 JSON the caller
    returns: {"ok": false, "error": "helper_too_old", ...}. Commands older than 1.5 always pass."""
    if (group, cmd) not in COMMANDS_1_5:
        return None
    v = helper_version(path)
    if v is not None and v >= MIN_ACTIONS_VERSION:
        return None
    return {
        "ok": False,
        "error": "helper_too_old",
        "service": group,
        "installed": _fmt(v),
        "needs": _fmt(MIN_ACTIONS_VERSION),
        "message": (
            f"`{group} {cmd}` needs harbor-mac {_fmt(MIN_ACTIONS_VERSION)} "
            "(installed in the next setup session)"
        ),
    }
