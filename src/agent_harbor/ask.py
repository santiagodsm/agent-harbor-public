"""Ask-the owner (backlog item 1; the design notes, 4.3, 2.7): the coordinator's desk.

How a question travels (the design notes):

1. A Shelly/Inky chat session calls the `ask_owner` MCP tool (tools/ask/server.py). The tool
   checks the question with `check_request` below, writes it to the run's ask file
   (HARBOR_ASK_FILE, set by the worker) and tells the model to end its turn.
2. The worker (worker/ask_park.py) stops the session if it keeps going, reads the ask file and
   reports it with the completion (`ask` in the body). The worker sets caller and scope itself;
   the model's text never decides who answers.
3. `AskDesk.park` (here) re-checks the question, records an `ask_request` row bound to the payload
   hash, parks the task ('waiting_for_approval': the lease is already released, the worker takes
   other work) and has Pilot post the question in the task's topic with buttons.
4. The owner taps a button or replies with text (gateway/ask_topic.py). `AskDesk.answer` checks
   the user (only the scope's owner: today 1000000001), the hash, single use and expiry, stores
   the answer and re-queues the task for the same worker.
5. The next lease of that task (`apply_resume`, called from Database.lease_next) carries the answer
   as the prompt and the parked Claude session id, so the worker resumes the same session
   (`claude --resume`). If that session is gone from the machine, the worker's existing fallback
   starts a fresh session with the topic history; the resume prompt also repeats the original
   request. The answer is delivered once: status 'resumed' when that run's completion is recorded
   (a run lost before it reports leaves it 'answered' for the retry).

Never a password or secret: `check_request` refuses questions that ask for one, a free-text answer
that looks like a secret is not relayed, and the tool description says so.

This module is imported by the MCP server too (venv python), so the module level stays light:
stdlib + pydantic only; coordinator imports happen inside the desk's methods.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from datetime import timedelta

from pydantic import BaseModel, ConfigDict, Field

from agent_harbor import messages_card as MC  # task 0109 (M4): the text card (stdlib only)
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.ask")

TOOL_NAME = "ask_owner"
CALLBACK_PREFIX = "ask:"
OUT_KIND = "ask"  # outbound_message.kind of question messages
PARKED_STATUS = "waiting_for_approval"  # existing task status: waiting on the owner
DEFAULT_TTL_S = 3 * 24 * 3600  # an unanswered question expires after 3 days (task fails, Pilot says so)
MAX_QUESTION = 800
MAX_OPTIONS = 6
MAX_OPTION = 40
MAX_WHY = 300
MAX_ACTION_TEXT = 2000
MAX_ANSWER = 2000

# ---- policy (shared with the MCP server) -----------------------------------------------------------

# Words that name a secret. A question that mentions one AND allows a free-text answer is refused:
# the answer could carry the secret. With buttons only, nothing secret can flow back.
_SECRET = (
    r"(?:pass(?:word|code|phrase)s?|contraseñ\w*|clave\s+(?:de\s+acceso|secreta)|"
    r"one[- ]time\s+(?:code|password)|otp|2fa|mfa|verification\s+code|security\s+code|"
    r"c[oó]digo\s+de\s+(?:verificaci[oó]n|seguridad|acceso)|cvv|cvc|card\s+number|"
    r"n[uú]mero\s+de\s+tarjeta|account\s+number|routing\s+number|ssn|social\s+security|"
    r"api[ _-]?keys?|access[ _-]?tokens?|auth[ _-]?tokens?|bot\s+token|secret(?:s|\s+key)?|"
    r"credentials?|credenciales|private\s+key|seed\s+phrase|recovery\s+(?:code|phrase|key)s?|pin|nip|"
    r"log[- ]?in\s+(?:codes?|details|info|credentials?|data)|sign[- ]?in\s+codes?|"
    r"datos\s+de\s+(?:acceso|inicio\s+de\s+sesi[oó]n|login)|"
    r"c[oó]digos?\s+(?:de\s+)?(?:inicio\s+de\s+sesi[oó]n|login|sms|2fa|otp|un\s+solo\s+uso)|"
    r"(?:sms|text|email|e-mail)\s+codes?|access\s+codes?|one[- ]time\s+codes?|"
    r"two[- ]factor|dos\s+factores|authenticator)"
)
# Words that may name a secret but are common in normal questions (Inky asks about code; Shelly
# about a login page). They do not refuse a free-text answer, but a 4-8 digit answer to a question
# that contains one (or any word above) is treated as a one-time code: refused, never stored or
# relayed (looks_like_secret). They do refuse a question that asks the owner to hand one over.
_MAYBE_SECRET = (
    r"(?:codes?|c[oó]digos?|tokens?|log[- ]?ins?|sign[- ]?ins?|claves?|verification|verificaci[oó]n)"
)
_SECRET_WORDS = re.compile(r"(?i)\b" + _SECRET + r"\b")
_SECRETISH_WORDS = re.compile(r"(?i)\b(?:" + _SECRET + "|" + _MAYBE_SECRET + r")\b")
# A question that explicitly asks the owner to hand over a secret is refused even with buttons.
_ASKS_FOR_SECRET = re.compile(
    r"(?i)\b(?:send|give|tell|share|type|enter|paste|provide|need|what\s+is|what's|which\s+is|"
    r"dame|d[ií]me|env[ií]a(?:me)?|manda(?:me)?|p[aá]same|escribe|necesito|cu[aá]l\s+es)\b"
    r"[^.?!\n]{0,60}?\b" + _SECRET + r"\b"
)
# "send me the code", "dame el código", "what's the token": the hand-over verbs right before a
# maybe-secret word (short gap, so "tell me if the code looks right" is not caught).
_ASKS_FOR_MAYBE_SECRET = re.compile(
    r"(?i)\b(?:send|give|tell|type|enter|paste|provide|forward|read|what\s+is|what's|"
    r"dame|d[ií]me|env[ií]a(?:me)?|manda(?:me)?|p[aá]same|escribe|reenv[ií]a(?:me)?|cu[aá]l\s+es)\b"
    r"(?:\s+(?:me|us|it|nos|me\s+the|the|your|that|this|el|la|los|las|tu|su|ese|esa|este|esta|"
    r"of|de|del|new|nuevo|nueva|6-digit|digit)){0,3}\s+" + _MAYBE_SECRET + r"\b"
)
_CODE_ANSWER = re.compile(r"^\d{4,8}$")
# Task 0143 (item H): "Approve B?" with no word about what B is. An option label that is only a
# letter or a number, and a question that is only a verb plus a bare letter/number, are refused.
_BARE_LABEL = re.compile(r"^\(?(?:[A-Za-z]|[0-9]{1,2})[.):]?$")
_BARE_QUESTION = re.compile(
    r"(?i)^\s*(?:approve|ok(?:ay)?|go\s+with|use|pick|choose|confirm|do|apruebas?|aprobar)?\s*"
    r"(?:option|opci[oó]n|plan|choice|item|#)?\s*\(?(?:[A-Za-z]|[0-9]{1,2})\)?\s*[?.!]*\s*$"
)


def check_request(
    question: str, options, free_text: bool, kind: str, action, *, agent: bool = True
) -> str | None:
    """None if the request may be posted, else the refusal reason (shown to the model and logged).
    Used by the MCP server (fast feedback) and again by the coordinator (authoritative).
    `agent=False` (a project program's channel question, 0064): the bare-letter rule of 0143 H is
    for agents' plan approvals; a program's fixed buttons keep working as before."""
    if not isinstance(question, str) or not question.strip():
        return "the question is empty"
    if len(question) > MAX_QUESTION:
        return f"the question is longer than {MAX_QUESTION} characters; make it short"
    if kind == "takeover":  # task 0110 (B2): only the browser_takeover tool asks this kind
        return "kind 'takeover' comes only from the browser_takeover tool, not from ask_owner"
    if kind not in ("question", "approval"):
        return "kind must be 'question' or 'approval'"
    if not isinstance(options, list) or len(options) > MAX_OPTIONS:
        return f"options must be a list of at most {MAX_OPTIONS} short labels"
    for o in options:
        if not isinstance(o, str) or not o.strip() or len(o) > MAX_OPTION:
            return f"each option must be a non-empty label of at most {MAX_OPTION} characters"
    if len({o.strip().lower() for o in options}) != len(options):
        return "options must be different from each other"
    if kind == "question" and not options and not free_text:
        return "give options or allow a free-text answer"
    if agent and (_BARE_QUESTION.match(question) or any(_BARE_LABEL.match(o.strip()) for o in options)):
        return (
            "say what you are asking about: restate the subject in one line and name each option by "
            "its content, never by a letter or number alone"
        )
    if kind == "approval":
        if not isinstance(action, dict) or not str(action.get("text") or "").strip():
            return "an approval needs action.text: the exact command, message or payload to approve"
        if len(str(action.get("text"))) > MAX_ACTION_TEXT:
            return f"action.text is longer than {MAX_ACTION_TEXT} characters"
    texts = [question, *options]
    if isinstance(action, dict):
        texts.append(str(action.get("summary") or ""))
    joined = "\n".join(texts)
    if _ASKS_FOR_SECRET.search(joined) or _ASKS_FOR_MAYBE_SECRET.search(joined):
        return "questions must never ask for a password, code, key or other secret"
    if free_text and _SECRET_WORDS.search(joined):
        return (
            "a question that mentions a password, code, key or other secret may not take a "
            "free-text answer (the answer could carry the secret); offer buttons only"
        )
    return None


# ---- email approvals from chat (task 0065) ----------------------------------------------------------
#
# A chat session that wants to send an email asks for an approval with the structured `mail` field
# (to, cc, bcc, subject, body, from). The coordinator, not the model, renders what Telegram shows
# from that object and computes harbor-mac's payload hash of it (OPERATIONS 13.2), stored as
# ask_request.send_hash. Migration 0023 exposes approved rows in `harbor_mac_approval` as
# approval id "ask-<ask_id>", so `harbor-mail send --approval ask-<id>` works for exactly that
# message, once (helper ledger + send_used_at when the resumed run reports).

MAIL_ACTION = "mail.send"
SEND_APPROVAL_PREFIX = "ask-"
DEFAULT_FROM = SETTINGS.mail_personal
# The owner's own sending addresses (the accounts set up in Mail on the mini). Any other `from` is
# refused: Shelly sends only as the owner, from one of his accounts.
SEND_FROM = tuple(a for a in (SETTINGS.mail_personal, SETTINGS.mail_work) if a)  # as in tools/mail and OPERATIONS 12.5
# The display name on the From line (task 0072): `owner_display_name` in
# <HARBOR_HOME>/config/mail-allowlist.json, else this. The approved and hashed `from` is the full
# "Sam Rivera <address>" string, and harbor-mac gives Mail exactly that as the sender.
DEFAULT_DISPLAY_NAME = SETTINGS.display_name
MAIL_ALLOWLIST = "config/mail-allowlist.json"
# Letters (ASCII or Latin), spaces and . ' - only: no quotes, commas or angle brackets, so the name
# cannot carry a second address. Same rule as harbor-mac's isDisplayName.
_NAME_WORD = r"[A-Za-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f.'-]+"
_DISPLAY_NAME = re.compile(rf"^{_NAME_WORD}(?: {_NAME_WORD})*$")
_NAMED_FROM = re.compile(r"^(?P<name>.*) <(?P<addr>[^<>]*)>$")
# Task 0073: formatted (HTML) email goes out through iCloud's SMTP server
# (agent_harbor.mail_html), which sends only as the iCloud address. Its own action, so a plain-text
# approval can never be used by the SMTP sender and an HTML approval never by harbor-mac.
MAIL_HTML_ACTION = "mail.send_html"
MAIL_FORMATS = ("text", "html")
HTML_FROM = (SETTINGS.mail_icloud,)
# A send approval is good for 45 minutes after the owner answers (review fix 4), not for the
# question's 3-day lifetime; migration 0023's view applies it (SEND_APPROVAL_TTL_S there).
SEND_APPROVAL_TTL_S = 45 * 60
MAX_RECIPIENTS = 20
MAX_SUBJECT = 300
# ASCII only (review fix 2): no look-alike Unicode in an address the owner approves.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_EMAIL = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@" + _LABEL + r"(?:\." + _LABEL + r")+$", re.ASCII)
# Invisible and bidi formatting characters: they can make the card read differently from what is
# sent (zero-width, LRM/RLM, embeddings/overrides, isolates, BOM; release 2 review: also soft hyphen
# U+00AD, Mongolian vowel separator U+180E, word joiner and invisible operators U+2060-2064, and the
# tag characters U+E0000-E007F). Refused in subject and body.
_INVISIBLE = re.compile(
    "[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]"
)
# A formatted (HTML) body must be read the same way by Python and by the helper's ICU regexes
# (agent_harbor.mail_html): no control characters but tab and newline, no C1 controls, no line or
# paragraph separators.
_HTML_BODY_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")
_CONTROL = re.compile("[\x00-\x1f\x7f]")
# More than 3 blank lines in a row could push the rest of the body out of sight on the card; the
# card shows the body exactly (no collapsing), so such a body is refused instead.
_BLANK_RUN = re.compile(r"\n(?:[ \t\u00a0]*\n){4,}")


def approval_ref_of(c, row) -> str:
    """The real id of an approval card: the engine email path's engine_approval id when there is
    one (harbor-mac reads that id), else the chat approval id ask-<n>."""
    try:
        r = c.execute("SELECT approval_id FROM engine_approval WHERE ask_id=?", (row["ask_id"],)).fetchone()
    except sqlite3.Error:
        r = None
    return str(r[0]) if r is not None else send_approval_id(row["ask_id"])


MAX_TRACKER_ITEMS = 5  # tracked actions one approval card may name


def tracker_person_scope(c, scope: str | None) -> tuple[str, str]:
    """(person, settings scope) of a card's scope: chat cards carry 'personal' (the lease has no
    scope), tracker items live in 'personal:owner' (review r2 should-fix 1), so both sides are
    normalized the same way (access.settings_scope)."""
    from agent_harbor import messages_send as MSND

    person = MSND.resolve_person(c, scope or "personal")
    return person, MSND.settings_scope(person, scope or "personal")


def tracker_named(c, scope: str | None, ids) -> tuple[list[dict] | None, str | None]:
    """Park time (review r2 should-fix 2): the tracked actions the session named on this card,
    checked by code: each must exist in the card's person and scope and be waiting for his OK.
    ([{"id", "title"}], None) or (None, why not). The title is shown on the card and is part of
    the question's payload hash, so he sees exactly which items his answer moves."""
    if not ids:
        return [], None
    if not isinstance(ids, list) or len(ids) > MAX_TRACKER_ITEMS:
        return None, f"at most {MAX_TRACKER_ITEMS} tracked actions on one card"
    person, sc = tracker_person_scope(c, scope)
    out, seen = [], set()
    for i in ids:
        if isinstance(i, bool) or not isinstance(i, int) or i in seen:
            return None, "tracked actions are named by their number, once each"
        seen.add(i)
        try:
            r = c.execute(
                "SELECT item_id, title, status FROM action_item WHERE item_id=? AND person=? AND scope=?",
                (i, person, sc),
            ).fetchone()
        except sqlite3.Error:
            r = None
        if r is None:
            return None, f"no tracked action {i} here"
        if r["status"] != "waiting_for_approval":
            return None, f"tracked action {i} is not waiting for your OK"
        out.append({"id": int(r["item_id"]), "title": _one_line(r["title"])[:200]})
    return out, None


def _one_line(v) -> str:
    return " ".join(str(v or "").split())


def tracker_items_for(c, row, ref: str) -> list:
    """Family Action Tracker items this approval moves: only those code recorded on the card at
    park time (action.tracker, shown on the card, in its payload hash), still waiting for his OK in
    the card's normalized person and scope. Never by the task link alone, never by approval refs
    a model wrote (review r2 should-fix 2). `ref` is kept for the contract."""
    try:
        a = json.loads(row["action"] or "{}")
    except (TypeError, ValueError):
        return []
    named = a.get("tracker") if isinstance(a, dict) else None
    if not isinstance(named, list) or not named:
        return []
    person, sc = tracker_person_scope(c, row["scope"])
    out = []
    for n in named[:MAX_TRACKER_ITEMS]:
        iid = n.get("id") if isinstance(n, dict) else None
        if not isinstance(iid, int) or isinstance(iid, bool):
            continue
        try:
            r = c.execute(
                "SELECT item_id, person, scope, source_refs, approval_refs FROM action_item"
                " WHERE item_id=? AND person=? AND scope=? AND status='waiting_for_approval'",
                (iid, person, sc),
            ).fetchone()
        except sqlite3.Error:  # no tracker table (an old schema): nothing linked
            return []
        if r is not None:
            out.append(r)
    return out


def tracker_answer(c, row, choice: str, answer: str | None, actor: str) -> list[int]:
    """Round 2 (0118 b): his answer on an approval card moves the linked tracker items:
    approve -> action_tracker.approve (running: approved is never complete), reject ->
    action_tracker.reject, both with the approval's real id. A change request on an email card
    ("change it like this") is not a final no: the item keeps waiting for the redraft's card.
    Never fails the answer. Returns the item ids moved."""
    if choice == "reject" and str(answer or "").startswith(CHANGE_PREFIX):
        return []
    moved: list[int] = []
    try:
        from agent_harbor import action_tracker as AT

        ref = approval_ref_of(c, row)
        for it in tracker_items_for(c, row, ref):
            if choice == "approve":
                res = AT.approve(
                    c, it["person"], it["scope"], int(it["item_id"]), actor=actor, approval_ref=ref
                )
            else:
                res = AT.reject(
                    c, it["person"], it["scope"], int(it["item_id"]), actor=actor, approval_ref=ref,
                    reason="Owner said no on the card",
                )
            if res.ok:
                moved.append(int(it["item_id"]))
            else:
                log.info("tracker item %s not moved: %s", it["item_id"], res.text[:200])
    except Exception:  # noqa: BLE001 - the answer itself must go through
        log.exception("tracker update for ask %s failed", row["ask_id"])
    return moved


def send_approval_id(ask_id: int) -> str:
    """The approval id harbor-mac reads for a chat email approval (helper accepts [A-Za-z0-9_-])."""
    return f"{SEND_APPROVAL_PREFIX}{int(ask_id)}"


def owner_display_name(path=None) -> str:
    """The owner's From display name from the mail allowlist file (`owner_display_name`), else
    DEFAULT_DISPLAY_NAME. A missing, unreadable or invalid value falls back to the default."""
    import os
    from pathlib import Path

    if path is None:
        home = os.environ.get("HARBOR_HOME") or SETTINGS.mini_home / "agent-harbor"
        path = Path(home) / MAIL_ALLOWLIST
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        data = None
    name = data.get("owner_display_name") if isinstance(data, dict) else None
    if isinstance(name, str) and len(name.strip()) <= 64 and _DISPLAY_NAME.match(name.strip()):
        return name.strip()
    return DEFAULT_DISPLAY_NAME


def from_address(sender: str) -> str:
    """The address part of a `from` ("Name <addr>" or a bare address)."""
    m = _NAMED_FROM.match(sender.strip())
    return (m.group("addr") if m else sender).strip()


def check_mail(mail) -> tuple[dict | None, str | None]:
    """(the canonical message, None) or (None, refusal reason). Canonical = exactly the six keys
    harbor-mac hashes, lists of addresses, `from` = "<display name> <address>" with the address
    defaulted to owner@example.com (task 0072). The checks
    mirror the helper's (an address it would refuse is refused here first, with a clearer reason).
    Task 0073: `format` "html" (Markdown body, sent formatted through iCloud SMTP) adds a seventh
    key, "format": "html", and the address defaults to the iCloud one (same display name); plain text
    (format absent or "text") stays exactly the six keys."""
    if not isinstance(mail, dict):
        return None, "mail must be an object with to, cc, bcc, subject, body, from"
    unknown = set(mail) - {"to", "cc", "bcc", "subject", "body", "from", "format"}
    if unknown:
        return None, f"mail has unknown fields: {', '.join(sorted(unknown))}"
    out: dict = {}
    for k in ("to", "cc", "bcc"):
        v = mail.get(k)
        if v is None:
            v = []
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list) or not all(isinstance(a, str) for a in v):
            return None, f"mail.{k} must be a list of email addresses"
        v = [a.strip() for a in v if a.strip()]
        for a in v:
            if len(a) > 254 or not _EMAIL.match(a):
                return None, f"not an email address: {a[:80]}"
        out[k] = v
    if not out["to"]:
        return None, "mail.to needs at least one address"
    if len(out["to"]) + len(out["cc"]) + len(out["bcc"]) > MAX_RECIPIENTS:
        return None, f"at most {MAX_RECIPIENTS} recipients"
    subject = mail.get("subject") or ""
    body = mail.get("body") or ""
    fmt = mail.get("format") or "text"
    if not isinstance(fmt, str) or fmt.strip().lower() not in MAIL_FORMATS:
        return None, "mail.format must be \"html\" (formatted, from Markdown) or \"text\""
    html = fmt.strip().lower() == "html"
    sender = mail.get("from") or ""
    if isinstance(sender, str):
        sender = sender.strip()
    sender = sender or (HTML_FROM[0] if html else DEFAULT_FROM)
    if not isinstance(subject, str) or not isinstance(body, str) or not isinstance(sender, str):
        return None, "mail.subject, mail.body and mail.from must be text"
    if len(subject) > MAX_SUBJECT or _CONTROL.search(subject):
        return None, (
            f"mail.subject must be one line of at most {MAX_SUBJECT} characters, without tabs or "
            "control characters"
        )
    if _INVISIBLE.search(subject) or _INVISIBLE.search(body):
        return None, "mail.subject and mail.body must not contain invisible or bidi formatting characters"
    if not body.strip():
        return None, "mail.body is empty"
    if "\x00" in body:
        return None, "mail.body contains a NUL character"
    if _BLANK_RUN.search(body.replace("\r\n", "\n")):
        return None, "mail.body has more than 3 blank lines in a row; remove them"
    if html:
        # release 2 review: the helper renders this exact source itself, so it must parse the same
        # way there, and what the owner approves must be fully visible in the HTML (no hidden table
        # cells, no link text that names another site)
        if _HTML_BODY_BAD.search(body):
            return None, (
                "mail.body has control characters; a formatted email allows only text, tabs and newlines"
            )
        from agent_harbor import mail_html

        why = mail_html.check_markdown(body)
        if why:
            return None, f"mail.body cannot be sent formatted: {why}"
    # Shelly may write the bare address or "Name <address>"; only the address is hers to choose.
    # The display name always comes from config (task 0072), so the canonical form is idempotent.
    address = from_address(sender)
    if html and address.isascii() and address.lower() in SEND_FROM:
        return None, (
            f"formatted (HTML) email goes out through iCloud and only as {HTML_FROM[0]}; leave from "
            f"empty (or {HTML_FROM[0]}), or send plain text (format \"text\") from {address.lower()}"
        )
    allowed = HTML_FROM if html else SEND_FROM
    if not address.isascii() or address.lower() not in allowed:
        return None, f"mail.from must be one of Owner's accounts: {', '.join(allowed)}"
    out.update(subject=subject, body=body, **{"from": f"{owner_display_name()} <{address.lower()}>"})
    if html:
        out["format"] = "html"
    if len(render_mail(out)) > MAX_ACTION_TEXT:
        return None, (
            f"the email is too long to show for approval (at most {MAX_ACTION_TEXT} characters with the "
            "headers); shorten it"
        )
    return out, None


def render_mail(m: dict) -> str:
    """What Telegram shows for an email approval: every header that decides where it goes, then
    the full body. Rendered by the coordinator from the same object it hashes."""
    def addrs(k: str) -> str:
        return ", ".join(m.get(k) or []) or "(none)"

    lines = [f"From: {m.get('from') or DEFAULT_FROM}", f"To: {addrs('to')}", f"Cc: {addrs('cc')}"]
    if m.get("bcc"):
        lines.append(f"Bcc: {addrs('bcc')}")
    lines.append(f"Subject: {m.get('subject') or ''}")
    if m.get("format") == "html":
        lines.append("Format: formatted HTML (Markdown below converted; links shown in full)")
    return "\n".join(lines) + "\n\n" + (m.get("body") or "")


def mail_action(m: dict) -> str:
    """The approval's action: 'mail.send_html' for formatted mail (task 0073), else 'mail.send'."""
    return MAIL_HTML_ACTION if m.get("format") == "html" else MAIL_ACTION


def mail_send_command(m: dict, approval_id: str) -> str:
    sub = "send-html" if m.get("format") == "html" else "send"
    return f"harbor-mail {sub} --approval {approval_id} --input -"


def mail_hash(m: dict) -> str:
    """harbor-mac's payload hash (OPERATIONS 13.2; same as engine.executor.mail_hash). For a
    formatted email (task 0073) the action is 'mail.send_html' and "format": "html" is hashed
    too, so the approval binds the exact Markdown source and the format."""
    body = {
        "action": mail_action(m),
        "to": list(m.get("to") or []),
        "cc": list(m.get("cc") or []),
        "bcc": list(m.get("bcc") or []),
        "subject": m.get("subject") or "",
        "body": m.get("body") or "",
        "from": m.get("from") or "",
    }
    if m.get("format") == "html":
        body["format"] = "html"
    return hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()


# ---- contact approvals from chat (task 0067) ---------------------------------------------------------
#
# Same pattern as email: a chat session asks with the structured `contact` field, the coordinator
# checks it, renders the Telegram card from it (for an edit: old -> new per field) and stores
# harbor-mac's payload hash (OPERATIONS 13.5) in ask_request.send_hash with send_action
# contacts.add / contacts.update (migration 0024). The helper then applies exactly that change,
# once, with approval id "ask-<ask_id>". There is no delete, in the helper or here.
#
#   contact = {"op": "add", "contact": {fields}}
#           | {"op": "update", "id": "<contact id>", "before": {record from `contacts get`},
#              "changes": {only the fields to change}}
#
# fields: given_name, family_name, organization, birthday ("YYYY-MM-DD", "--MM-DD", "" clears),
# emails / phones ([{"label", "value"}]), postal_addresses ([{"label", "street", "city", "state",
# "postal_code", "country"}]). A list replaces the whole list. The only normalization (identical in
# the helper): a missing label is "other", missing address parts are "".
# For an update, `modified` = sha256(canonical(before)) is the helper's modification stamp: the
# helper refuses the change when the live contact no longer hashes to it, so the "old" values on
# the card are exactly what the contact holds when the change is applied.

CONTACT_ADD = "contacts.add"
CONTACT_UPDATE = "contacts.update"
CONTACT_ACTIONS = (CONTACT_ADD, CONTACT_UPDATE)
CONTACT_TOOL = "harbor-contacts-edit"
_CONTACT_STRINGS = (("given_name", 100), ("family_name", 100), ("organization", 200))
_ADDRESS_PARTS = (("street", 300, True), ("city", 100, False), ("state", 100, False),
                  ("postal_code", 40, False), ("country", 100, False))
_RECORD_KEYS = (
    "given_name", "family_name", "organization", "emails", "phones", "postal_addresses", "birthday"
)
MAX_CONTACT_ITEMS = 20
MAX_CONTACT_JSON = 20_000
_PHONE = re.compile(r"^[0-9 +\-().,;/*#xX]{3,40}$")
_HELPER_EMAIL_BAD = set(' <>,;:"()[]\\')


def _ctrl(s: str, multiline: bool = False) -> bool:
    # Session release 0068: invisible/bidi characters are refused in contact fields too, as in the
    # 0065 mail checks, so the approval card reads exactly like the change that is applied.
    if _INVISIBLE.search(s):
        return True
    for ch in s:
        o = ord(ch)
        if o < 0x20 or o == 0x7F:
            if multiline and ch in "\n\r\t":
                continue
            return True
    return False


def _helper_email(s: str) -> bool:
    """harbor-mac's isEmail (so a value Python accepts is never refused by the helper)."""
    if len(s) > 254 or _ctrl(s) or any(c in _HELPER_EMAIL_BAD or c.isspace() for c in s):
        return False
    parts = s.split("@")
    if len(parts) != 2 or not parts[0]:
        return False
    d = parts[1]
    return "." in d and not d.startswith(".") and not d.endswith(".") and ".." not in d


def _birthday_ok(s: str) -> bool:
    import calendar

    m = re.fullmatch(r"(?:([0-9]{4})|-)-([0-9]{2})-([0-9]{2})", s)
    if not m:
        return False
    year = int(m.group(1)) if m.group(1) else 2000
    if not 1800 <= year <= 2200:
        return False
    month, day = int(m.group(2)), int(m.group(3))
    return 1 <= month <= 12 and 1 <= day <= calendar.monthrange(year, month)[1]


def _label(v, where: str) -> str:
    if v is None:
        return "other"
    if not isinstance(v, str) or not 1 <= len(v) <= 40 or _ctrl(v):
        raise ValueError(f"{where}.label must be 1-40 characters")
    return v


def contact_fields(d) -> dict:
    """Check and normalize the contact fields present in `d` (the helper's contactFields).
    Raises ValueError with the reason."""
    if not isinstance(d, dict):
        raise ValueError("the contact fields must be an object")
    known = {k for k, _ in _CONTACT_STRINGS} | {"birthday", "emails", "phones", "postal_addresses"}
    unknown = set(d) - known
    if unknown:
        raise ValueError(f"unknown contact fields: {', '.join(sorted(unknown))} (no notes, photos or delete)")
    out: dict = {}
    for k, n in _CONTACT_STRINGS:
        if k in d:
            v = d[k]
            if not isinstance(v, str) or len(v) > n or _ctrl(v):
                raise ValueError(f"{k} must be text of at most {n} characters")
            out[k] = v
    if "birthday" in d:
        b = d["birthday"]
        if not isinstance(b, str) or (b and not _birthday_ok(b)):
            raise ValueError("birthday must be YYYY-MM-DD, --MM-DD (no year) or empty to clear it")
        out["birthday"] = b

    def items(key: str) -> list | None:
        if key not in d:
            return None
        v = d[key]
        if not isinstance(v, list) or not all(isinstance(i, dict) for i in v):
            raise ValueError(f"{key} must be a list of objects")
        if len(v) > MAX_CONTACT_ITEMS:
            raise ValueError(f"{key}: at most {MAX_CONTACT_ITEMS} items")
        return v

    for key in ("emails", "phones"):
        lst = items(key)
        if lst is None:
            continue
        norm = []
        for i, it in enumerate(lst):
            if set(it) - {"label", "value"}:
                raise ValueError(f"{key}[{i}] takes only label and value")
            v = it.get("value")
            if not isinstance(v, str):
                raise ValueError(f"{key}[{i}].value is required")
            if key == "emails" and not (_helper_email(v) and _EMAIL.match(v)):
                raise ValueError(f"not an email address: {v[:80]}")
            if key == "phones" and not (_PHONE.match(v) and sum(c.isdigit() for c in v) >= 3):
                raise ValueError(f"not a phone number: {v[:80]}")
            norm.append({"label": _label(it.get("label"), f"{key}[{i}]"), "value": v})
        out[key] = norm
    lst = items("postal_addresses")
    if lst is not None:
        norm = []
        for i, it in enumerate(lst):
            if set(it) - {"label", *(p for p, _, _ in _ADDRESS_PARTS)}:
                raise ValueError(f"postal_addresses[{i}] has unknown keys")
            a = {"label": _label(it.get("label"), f"postal_addresses[{i}]")}
            for part, n, multi in _ADDRESS_PARTS:
                v = it.get(part)
                if v is None:
                    v = ""
                if not isinstance(v, str) or len(v) > n or _ctrl(v, multi):
                    raise ValueError(f"postal_addresses[{i}].{part} is invalid")
                a[part] = v
            if not any(a[p] for p, _, _ in _ADDRESS_PARTS):
                raise ValueError(f"postal_addresses[{i}] is empty")
            norm.append(a)
        out["postal_addresses"] = norm
    return out


def contact_record(d) -> dict:
    """The full record `harbor-contacts-edit get` prints (all seven keys), checked for shape only:
    live data may hold values the write checks would refuse, and it is hashed exactly as given."""
    if not isinstance(d, dict) or set(d) != set(_RECORD_KEYS):
        raise ValueError("before must be the `contact` object from harbor-contacts-edit get, unchanged")
    out: dict = {}
    for k in ("given_name", "family_name", "organization", "birthday"):
        if not isinstance(d[k], str) or len(d[k]) > 1000:
            raise ValueError(f"before.{k} must be text")
        out[k] = d[k]
    shapes = {"emails": ("label", "value"), "phones": ("label", "value"),
              "postal_addresses": ("label", *(p for p, _, _ in _ADDRESS_PARTS))}
    for k, keys in shapes.items():
        v = d[k]
        if not isinstance(v, list) or len(v) > 200:
            raise ValueError(f"before.{k} must be a list")
        for it in v:
            if not isinstance(it, dict) or set(it) != set(keys) or not all(
                isinstance(it[x], str) and len(it[x]) <= 1000 for x in keys
            ):
                raise ValueError(f"before.{k} items must be as harbor-contacts-edit get printed them")
        out[k] = [dict(it) for it in v]
    return out


def contact_stamp(record: dict) -> str:
    """The helper's modification stamp of a contact record."""
    return hashlib.sha256(_canon(record).encode("utf-8")).hexdigest()


def check_contact(contact) -> tuple[dict | None, str | None]:
    """(the canonical change, None) or (None, refusal reason). Canonical:
    {"op": "add", "contact": fields} or
    {"op": "update", "id", "modified", "before": record, "changes": fields}."""
    if not isinstance(contact, dict):
        return None, "contact must be an object with op and the change"
    try:
        if len(_canon(contact)) > MAX_CONTACT_JSON:
            return None, "the contact change is too large"
    except (TypeError, ValueError):
        return None, "the contact change could not be read"
    op = contact.get("op")
    try:
        if op == "add":
            if set(contact) - {"op", "contact"}:
                return None, "an add takes only op and contact"
            fields = contact_fields(contact.get("contact"))
            named = ("given_name", "family_name", "organization")
            if not any(str(fields.get(k) or "").strip() for k in named):
                return None, "a new contact needs given_name, family_name or organization"
            out = {"op": "add", "contact": fields}
        elif op == "update":
            if set(contact) - {"op", "id", "before", "changes", "modified"}:
                return None, "an update takes only op, id, before and changes"
            cid = contact.get("id")
            if not isinstance(cid, str) or not cid.strip() or len(cid) > 200 or _ctrl(cid):
                return None, "contact.id must be the id from harbor-contacts-edit get or find"
            before = contact_record(contact.get("before"))
            changes = contact_fields(contact.get("changes"))
            if not changes:
                return None, "changes is empty: nothing to update"
            stamp = contact_stamp(before)
            # `modified` is optional (computed from before); when given it must agree with it
            if "modified" in contact and contact["modified"] != stamp:
                return None, (
                    "modified does not match before: copy both from harbor-contacts-edit get, unchanged"
                )
            out = {"op": "update", "id": cid, "modified": stamp, "before": before, "changes": changes}
        elif op == "delete" or contact.get("delete"):
            return None, "contacts are never deleted; ask Owner to delete it himself"
        else:
            return None, "contact.op must be 'add' or 'update'"
    except ValueError as e:
        return None, str(e)
    if len(render_contact(out)) > MAX_ACTION_TEXT:
        return None, f"the change is too long to show for approval (at most {MAX_ACTION_TEXT} characters)"
    return out, None


def contact_action(c: dict) -> str:
    return CONTACT_ADD if c["op"] == "add" else CONTACT_UPDATE


def contact_hash(c: dict) -> str:
    """harbor-mac's payload hash of the change (OPERATIONS 13.5; `harbor-contacts-edit hash`)."""
    if c["op"] == "add":
        body = {"action": CONTACT_ADD, "contact": c["contact"]}
    else:
        body = {"action": CONTACT_UPDATE, "id": c["id"], "modified": c["modified"], "changes": c["changes"]}
    return hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()


def contact_helper_input(c: dict) -> dict:
    """The JSON the session pipes to `harbor-contacts-edit add|update --input -`."""
    if c["op"] == "add":
        return dict(c["contact"])
    return {"id": c["id"], "modified": c["modified"], **c["changes"]}


_FIELD_TITLES = {
    "given_name": "Given name", "family_name": "Family name", "organization": "Organization",
    "birthday": "Birthday", "emails": "Emails", "phones": "Phones", "postal_addresses": "Addresses",
}


def _show(key: str, v) -> str:
    if key in ("emails", "phones"):
        return "; ".join(f"{i['value']} ({i['label']})" for i in v) or "(none)"
    if key == "postal_addresses":
        parts = []
        for a in v:
            bits = (a["street"].replace("\n", " "), a["city"], a["state"], a["postal_code"], a["country"])
            line = ", ".join(x for x in bits if x)
            parts.append(f"{line} ({a['label']})")
        return "; ".join(parts) or "(none)"
    return v if v else "(empty)"


def _name(f: dict) -> str:
    n = " ".join(x for x in (f.get("given_name") or "", f.get("family_name") or "") if x).strip()
    return n or f.get("organization") or "(no name)"


def render_contact(c: dict) -> str:
    """What Telegram shows for a contact approval, rendered from the object that is hashed."""
    if c["op"] == "add":
        f = c["contact"]
        lines = ["Add a new contact (iCloud):"]
        for k in _FIELD_TITLES:
            if k in f and (f[k] or k not in ("emails", "phones", "postal_addresses")):
                lines.append(f"{_FIELD_TITLES[k]}: {_show(k, f[k])}")
        return "\n".join(lines)
    b, ch = c["before"], c["changes"]
    lines = [f"Edit contact: {_name(b)}", "Only these fields change (old -> new):"]
    for k in _FIELD_TITLES:
        if k in ch:
            old, new = _show(k, b[k]), _show(k, ch[k])
            lines.append(f"{_FIELD_TITLES[k]}: {old} -> {new}" + (" (unchanged)" if b[k] == ch[k] else ""))
    lines.append("Applied only if the contact has not changed since. Nothing is deleted.")
    return "\n".join(lines)


_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_\-+/=.:!@#$%^&*]{12,}$")


def looks_like_secret(text: str, question: str | None = None) -> bool:
    """A free-text answer that looks like a secret is never relayed to a session (or logged).
    With the question: a 4-8 digit answer (spaces and dashes ignored) to a question that mentions
    a code, login, token, password... is a one-time code, so it counts as a secret too."""
    from agent_harbor.worker import audit_hook  # stdlib-only module: the shared redaction patterns

    t = (text or "").strip()
    if not t:
        return False
    if question and _CODE_ANSWER.match(re.sub(r"[\s-]", "", t)) and _SECRETISH_WORDS.search(question):
        return True
    if audit_hook.redact(t) != t:
        return True
    # one unbroken token that looks generated or like a password: 20+ chars with letters and
    # digits, or 12+ chars mixing lower case, upper case and digits
    if not _TOKEN_SHAPE.match(t):
        return False
    lower, upper, digit = (bool(re.search(p, t)) for p in (r"[a-z]", r"[A-Z]", r"\d"))
    return (len(t) >= 20 and digit and (lower or upper)) or (lower and upper and digit)


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_hash(task_id: int, kind: str, question: str, options: list, free_text: bool, action) -> str:
    """The approval binding: sha256 over the exact payload the owner sees. A changed question or
    action is a different hash, so an old button cannot answer it."""
    body = {
        "task_id": int(task_id),
        "kind": kind,
        "question": question,
        "options": list(options),
        "free_text": bool(free_text),
        "action": action if action else None,
    }
    return hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()


def action_hash(tool: str, text: str) -> str:
    """Hash of one exact tool action (the risky-actions hook computes the same for a tool call)."""
    return hashlib.sha256(f"{tool}\n{text}".encode()).hexdigest()


def answerers(cfg, scope: str) -> set[int]:
    """Telegram user ids who may answer a question of this scope (PA 2.7: from the scope, never
    from model text). Personal, project and every other scope today: the owner only. The family
    phase adds its scopes here (spouse rules per scope) without changing callers."""
    return {int(cfg.authorized_user_id)}


# ---- worker report (the `ask` / `risky` fields of a completion) -----------------------------------


class AskActionIn(BaseModel):
    tool: str | None = Field(default=None, max_length=100)
    text: str = Field(default="", max_length=MAX_ACTION_TEXT)
    summary: str | None = Field(default=None, max_length=300)


class AskMailIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    # loose shapes here (lists or one string); check_mail decides what is valid
    to: list[str] | str | None = None
    cc: list[str] | str | None = None
    bcc: list[str] | str | None = None
    subject: str | None = Field(default=None, max_length=1000)
    body: str | None = Field(default=None, max_length=10_000)
    from_: str | None = Field(default=None, alias="from", max_length=300)
    format: str | None = Field(default=None, max_length=20)  # task 0073: "html" or "text"

    def as_dict(self) -> dict:
        d = {"to": self.to, "cc": self.cc, "bcc": self.bcc, "subject": self.subject, "body": self.body,
             "from": self.from_, "format": self.format}
        return {k: v for k, v in d.items() if v is not None}


class AskIn(BaseModel):
    # limits match worker/ask_park.sanitize (the worker clips before reporting); the real checks
    # are check_request's, in AskDesk.park
    question: str = Field(max_length=1000)
    options: list[str] = Field(default_factory=list, max_length=10)
    allow_free_text: bool = True
    kind: str = Field(default="question", max_length=20)
    why: str | None = Field(default=None, max_length=500)
    action: AskActionIn | None = None
    mail: AskMailIn | None = None  # task 0065: an email to approve (chat sessions)
    contact: dict | None = None  # task 0067: a contact add/edit to approve; check_contact decides
    takeover: dict | None = None  # task 0110 (B2): {"site", "reason"} of a browser takeover
    message: dict | None = None  # task 0109: a text to approve; messages_send.check_proposal decides
    # task 0143: the failed text approval ('ask-<n>') this card re-offers; checked at park time
    resend_of: str | None = Field(default=None, max_length=20)
    # review r2 should-fix 2: tracked actions (action tracker item numbers) this approval moves;
    # code checks them at park time and shows their titles on the card
    tracker_items: list[int] = Field(default_factory=list, max_length=10)
    session_id: str | None = Field(default=None, max_length=100)
    caller: str | None = Field(default=None, max_length=60)
    scope: str | None = Field(default=None, max_length=100)


class RiskyMatchIn(BaseModel):
    rule: str = Field(max_length=60)
    title: str | None = Field(default=None, max_length=200)
    mode: str = Field(max_length=10)
    decision: str = Field(max_length=30)
    tool: str | None = Field(default=None, max_length=100)
    excerpt: str | None = Field(default=None, max_length=400)


# ---- Telegram buttons --------------------------------------------------------------------------------


def callback(ask_id: int, code: str, phash: str) -> str:
    """'ask:<id>:<code>:<hash prefix>'; code o<i> (option i), a (approve), r (reject), x (stop),
    d (task 0143: [Details], posts the exact payload; never answers the card)."""
    return f"{CALLBACK_PREFIX}{int(ask_id)}:{code}:{phash[:12]}"


_CB_RE = re.compile(r"ask:([0-9]{1,9}):(o[0-9]|a|r|c|x|d):([0-9a-f]{12})")


def is_mail_approval(row) -> bool:
    """An approval of an email (chat card with `mail`, or the email path's mail.send): these take
    [Change] and a reply with what to change (task 0070: a correction for the profile)."""
    if row["kind"] != "approval" or not row["action"]:
        return False
    try:
        a = json.loads(row["action"])
    except ValueError:
        return False
    return isinstance(a, dict) and (
        isinstance(a.get("mail"), dict) or a.get("tool") in (MAIL_ACTION, MAIL_HTML_ACTION)
    )


def mail_draft_text(row) -> str:
    try:
        a = json.loads(row["action"] or "{}")
    except ValueError:
        return ""
    if isinstance(a.get("mail"), dict):
        return str(a["mail"].get("body") or "")
    return str(a.get("text") or "")


CHANGE_PREFIX = "change: "  # an email card answered with what to change: stored as a rejection


def parse_callback(data: str | None) -> tuple[int, str, str] | None:
    m = _CB_RE.fullmatch(data or "")
    return (int(m.group(1)), m.group(2), m.group(3)) if m else None


def is_callback(data: str | None) -> bool:
    return bool(data) and data.startswith(CALLBACK_PREFIX)


def buttons(row) -> dict:
    aid, ph = row["ask_id"], row["payload_hash"]
    rows: list[list[dict]] = []
    if row["kind"] == "approval":
        first = [
            {"text": "Approve", "callback_data": callback(aid, "a", ph)},
            {"text": "Reject", "callback_data": callback(aid, "r", ph)},
        ]
        if is_mail_approval(row):  # task 0070: [Change] = reply with what to change
            first.insert(1, {"text": "Change", "callback_data": callback(aid, "c", ph)})
        elif MC.is_text_card(row):  # task 0109: [Send] [Edit] [No]
            first = MC.first_row(aid, ph, callback, resend=MC.is_resend(row))
        elif is_plain_approval(row):  # task 0143: the exact payload is behind [Details]
            first.append({"text": "Details", "callback_data": callback(aid, "d", ph)})
        rows.append(first)
    else:
        opts = json.loads(row["options"] or "[]")
        for i, o in enumerate(opts):
            rows.append([{"text": o[:MAX_OPTION], "callback_data": callback(aid, f"o{i}", ph)}])
    rows.append([{"text": "Stop the task", "callback_data": callback(aid, "x", ph)}])
    return {"inline_keyboard": rows}


def _fenced(text: str) -> str:
    """A code fence around untrusted text: the gateway's converter (gateway/tg_format.to_html)
    HTML-escapes a fenced block and shows it in <pre> as-is (no markdown, no links). The fence is
    longer than any run of backticks in the text, so a line of ``` inside cannot close it."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def tracker_lines(row) -> str | None:
    """The tracked actions this card moves (review r2 should-fix 2), titles fenced (they can come
    from school mail or texts: T3)."""
    try:
        a = json.loads(row["action"] or "{}") if row["kind"] == "approval" else {}
    except (TypeError, ValueError):
        return None
    named = a.get("tracker") if isinstance(a, dict) else None
    if not isinstance(named, list) or not named:
        return None
    body = "\n".join(f"#{n.get('id')}: {n.get('title')}" for n in named if isinstance(n, dict))
    head = "Your answer also moves these tracked actions (Send/Approve: in progress; No/Reject: rejected):"
    return f"{head}\n{_fenced(body)}"


def question_text(row, label: str) -> str:
    text = _question_text(row, label)
    extra = tracker_lines(row)
    return f"{text}\n\n{extra}" if extra else text


# Task 0143: approvals whose exact payload is internal (an engine call is JSON) show a plain
# summary; the exact payload is one tap away ([Details]) and is still what the approval binds.
PLAIN_TOOLS = ("engine",)


def is_plain_approval(row) -> bool:
    if row["kind"] != "approval" or not row["action"]:
        return False
    try:
        a = json.loads(row["action"])
    except ValueError:
        return False
    return isinstance(a, dict) and a.get("tool") in PLAIN_TOOLS and not any(
        isinstance(a.get(k), dict) for k in ("mail", "contact", MC.KEY)
    )


def details_text(row) -> str:
    """[Details] of an approval card (task 0143): the exact payload the approval is bound to."""
    try:
        a = json.loads(row["action"] or "{}")
    except ValueError:
        a = {}
    body = str(a.get("text") or "")
    try:  # an engine call: pretty JSON, easier to read than one long line
        body = json.dumps(json.loads(body), indent=1, ensure_ascii=False, sort_keys=True)
    except ValueError:
        pass
    return "Exactly what Approve allows, once:\n" + _fenced(body[:3500])


def _question_text(row, label: str) -> str:
    if row["kind"] == "approval" and row["action"]:
        a = json.loads(row["action"])
        if isinstance(a.get("mail"), dict):
            return _mail_card(row, a, label)
        if isinstance(a.get("contact"), dict):
            return _contact_card(row, a, label)
        if isinstance(a.get(MC.KEY), dict):
            return MC.card_text(row, a, label)
        if is_plain_approval(row):
            # task 0143: one to three plain sentences and the buttons; no raw payload, no
            # internal names (the exact call is behind [Details])
            parts = [row["question"]]
            if row["why"]:
                parts.append(row["why"])
            return "\n\n".join([" ".join(parts), "Tap Approve or Reject. Details shows the exact request."])
    lines = [f"{label} asks: {row['question']}"]
    if row["why"]:
        lines.append(f"Why: {row['why']}")
    if row["kind"] == "approval" and row["action"]:
        a = json.loads(row["action"])
        if a.get("summary"):
            lines.append(f"Action: {a['summary']}")
        lines.append(f"Exact {a.get('tool') or 'payload'}:\n{a.get('text', '')}")
    if row["free_text"]:
        lines.append("Tap a button or reply to this message with your answer.")
    elif is_mail_approval(row):
        lines.append("Tap a button, or reply to this message with what you would change.")
    else:
        lines.append("Tap a button.")
    lines.append("Never send passwords or codes here.")
    return "\n\n".join(lines)


def _agent_note(row, a: dict) -> str:
    """Shelly's own words (question, why, summary): shown only after the real change, labelled as
    hers, inside their own fence, so nothing she writes can pose as the change itself."""
    note = [row["question"]]
    if row["why"]:
        note.append(f"Why: {row['why']}")
    if a.get("summary"):
        note.append(f"Summary: {a['summary']}")
    return _fenced("\n".join(note))


def _mail_card(row, a: dict, label: str) -> str:
    """Chat email approval (task 0065, review fix 3): the headers that decide where it goes come
    first, then the full body, all as escaped plain text in <pre> rendered from the hashed object;
    Shelly's own words follow, labelled as hers and also in <pre> (no hidden links). Task 0073: a
    formatted email says so on the first line (the From there is the coordinator's checked value)."""
    m = a["mail"]
    return "\n\n".join(
        [
            f"{label} wants to send this email. It goes out exactly as shown, once, only if you approve"
            + (
                f". It will be sent as formatted HTML from {m.get('from')} (bold, lists, links and tables "
                f"made from the text below; a copy goes to {SETTINGS.mail_icloud} as a record):"
                if m.get("format") == "html" else ":"
            ),
            _fenced(render_mail(m)),
            f"{label}'s note:",
            _agent_note(row, a),
            "Tap a button, or reply to this message with what you would change. Never send passwords "
            "or codes here.",
        ]
    )


def _contact_card(row, a: dict, label: str) -> str:
    """Contact add/edit approval (task 0067; task 0071 review fix): the mail card's layout. The real
    change, rendered by the coordinator from the hashed object, comes first in escaped <pre>; Shelly's
    question/why/summary only after it, fenced and labelled as her note. Before 0071 her text came
    first as formatted text, so she could show a fake "exact change" block above the real one."""
    return "\n\n".join(
        [
            f"{label} wants to change your Contacts. Applied exactly as shown, once, only if you approve:",
            _fenced(render_contact(a["contact"])),
            f"{label}'s note:",
            _agent_note(row, a),
            "Tap a button. Never send passwords or codes here.",
        ]
    )


def resume_prompt(row, original_prompt: str) -> str:
    if row["kind"] == "takeover":  # task 0110 (B2): handed back, skipped or expired
        from agent_harbor.browser import takeover as BT

        return BT.resume_prompt(row, original_prompt)
    q = row["question"]
    if row["kind"] == "approval":
        a = json.loads(row["action"] or "{}")
        mail = a.get("mail") if isinstance(a.get("mail"), dict) else None
        contact = a.get("contact") if isinstance(a.get("contact"), dict) else None
        if isinstance(a.get(MC.KEY), dict):  # task 0109: a text card ([Edit] never resumes)
            ans = MC.resume_text(row, a, send_approval_id(row["ask_id"]))
        elif row["answer_choice"] == "approve" and contact is not None:
            aid = send_approval_id(row["ask_id"])
            verb = contact.get("op") if contact.get("op") in ("add", "update") else "add"
            ans = (
                f"He APPROVED this exact contact change, once (approval id {aid}). Apply it now, "
                f"exactly as approved, with:\n{CONTACT_TOOL} {verb} --approval {aid} --input -\n"
                "and this JSON on stdin, unchanged (any change is refused and needs a new approval):\n"
                + json.dumps(contact_helper_input(contact), ensure_ascii=False, sort_keys=True)
                + "\nThen tell him in one line what you changed (or the exact error). If the error is "
                "contact_changed, the contact was edited since: read it again and ask for a new approval."
            )
        elif row["answer_choice"] == "approve" and mail is not None:
            ans = (
                "He APPROVED this exact email, once (approval id "
                f"{send_approval_id(row['ask_id'])}). Send it now, exactly as approved, with:\n"
                f"{mail_send_command(mail, send_approval_id(row['ask_id']))}\n"
                "and this JSON on stdin, unchanged (any change is refused and needs a new approval):\n"
                + json.dumps(mail, ensure_ascii=False, sort_keys=True)
                + "\nThen tell him in one line that it was sent (or the exact error)."
            )
        elif row["answer_choice"] == "approve":
            ans = (
                "He APPROVED this exact action, once: "
                f"{a.get('tool') or 'payload'}: {a.get('text', '')}\n"
                "Run it exactly as written (any change needs a new approval)."
            )
        elif mail is not None and str(row["answer"] or "").startswith(CHANGE_PREFIX):
            # task 0070: he replied to the email card with what to change (already recorded as a
            # correction for his profile by the coordinator)
            ans = (
                "He did NOT approve this email. He wants it changed:\n"
                + _fenced(str(row["answer"])[len(CHANGE_PREFIX):])
                + "\nRedraft it with that change (keep everything else he did not mention) and ask "
                "for approval of the new version (kind approval with mail). The correction is already "
                "recorded for his profile; do not record it again."
            )
        else:
            ans = "He REJECTED the action. Do not do it; continue without it or explain what you need."
    else:
        ans = f"His answer: {row['answer']}"
    orig = (original_prompt or "")[:4000]
    return (
        f"Owner answered your question (ask #{row['ask_id']}).\n"
        f"Your question was: {q}\n{ans}\n\n"
        "Continue the task from where you stopped. Do not ask the same question again.\n\n"
        "If this session lost the earlier context, the original request was:\n" + orig
    )


# ---- lease hook (called inside Database.lease_next's transaction) ---------------------------------------


def apply_resume(c, task_row, lease: dict) -> None:
    """If this task was parked on a question that the owner has answered, the lease carries the
    answer as the prompt and the parked Claude session.

    The answer stays 'answered' (only `resumed_execution_id` points at this lease) until that
    execution's completion is recorded (`mark_resumed`, from Coordinator.on_complete). A run that
    is lost before it reports (lease expired, worker gone, /retry) therefore leaves the answer and
    the approval grant in place for the next lease of the task (review fix 5). An approval grant
    can thus be handed out again to a retry of a run that never reported."""
    row = c.execute(
        "SELECT * FROM ask_request WHERE task_id=? AND status='answered' ORDER BY ask_id DESC LIMIT 1",
        (task_row["task_id"],),
    ).fetchone()
    if row is None:
        return
    lease["prompt"] = resume_prompt(row, task_row["prompt"])
    if row["session_id"]:
        lease["session_id"] = row["session_id"]
        c.execute(
            "UPDATE execution SET resume_session_id=? WHERE execution_id=?",
            (row["session_id"], lease["execution_id"]),
        )
    lease.pop("rollover", None)  # never summarize away the session that holds the question
    lease["ask"] = {"ask_id": row["ask_id"], "resume": True}
    if row["kind"] == "approval" and row["answer_choice"] == "approve" and row["action_hash"]:
        lease["ask_grant"] = {"ask_id": row["ask_id"], "action_hash": row["action_hash"]}
    c.execute(
        "UPDATE ask_request SET resumed_execution_id=? WHERE ask_id=? AND status='answered'",
        (lease["execution_id"], row["ask_id"]),
    )


def mark_resumed(c, execution_id: int) -> int:
    """The resumed execution's completion was recorded (ok or failed): its answer is delivered
    and is not handed to a later run. Returns how many rows changed."""
    # task 0065: a chat email approval is good for the resumed run only. Once that run has
    # reported, the approval is used (harbor_mac_approval.used_at), whether it sent or not; the
    # helper's own ledger already refuses a second send of the same id.
    c.execute(
        "UPDATE ask_request SET send_used_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"
        " WHERE resumed_execution_id=? AND status='answered' AND send_hash IS NOT NULL"
        " AND send_used_at IS NULL",
        (int(execution_id),),
    )
    cur = c.execute(
        "UPDATE ask_request SET status='resumed' WHERE resumed_execution_id=? AND status='answered'",
        (int(execution_id),),
    )
    return cur.rowcount


# ---- the desk ------------------------------------------------------------------------------------------


class AskDesk:
    """Coordinator side: park, answer, expire. Telegram-neutral (rows and outbox only)."""

    def __init__(self, coordinator):
        self.co = coordinator

    @property
    def db(self):
        return self.co.db

    @property
    def cfg(self):
        return self.co.cfg

    def ttl_s(self) -> int:
        return int(getattr(self.cfg, "ask_ttl_s", DEFAULT_TTL_S))

    def row(self, ask_id: int):
        return self.db.one("SELECT * FROM ask_request WHERE ask_id=?", (int(ask_id),))

    # ---- park ----------------------------------------------------------------------------------------

    def park(self, agent_id: str, info: dict, report: dict) -> bool:
        """Called from Coordinator.on_complete (inside the completion transaction) when the worker
        reported a question. True: the task is parked and the question queued (no normal reply).
        False: refused or not applicable; the normal reply goes out (with a Pilot note if refused)."""
        from agent_harbor.coordinator.service import agent_label
        from agent_harbor.db.repository import iso

        raw = report.get("ask")
        if not isinstance(raw, dict):
            return False
        task_id = int(info["task_id"])
        t = self.db.task(task_id)
        if t is None:
            return False
        if t["kind"] != "chat":
            log.warning("task %s: ask from a %s task ignored (chat tasks only)", task_id, t["kind"])
            return False
        try:
            a = AskIn.model_validate(raw)
        except Exception:  # noqa: BLE001 - a malformed ask is refused, never crashes the completion
            self._refuse(task_id, agent_id, "the question could not be read")
            return False
        if a.kind == "takeover":
            # task 0110 (B2): browser takeover (grant, web_app card, [Skip]); browser/takeover.py
            from agent_harbor.browser import takeover as BT

            return BT.park(self, agent_id, info, report, a)
        action = None
        if a.action is not None:
            action = {"tool": a.action.tool or "", "text": a.action.text, "summary": a.action.summary or ""}
        options = [o.strip() for o in a.options]
        send_hash = None
        if a.mail is not None:
            # task 0065: an email from a chat session. Telegram shows, and the approval binds,
            # what the coordinator renders and hashes here, never the model's own action text.
            if a.kind != "approval":
                self._refuse(task_id, agent_id, "an email needs kind 'approval'")
                return False
            mail, why_not = check_mail(a.mail.as_dict())
            if mail is None:
                self._refuse(task_id, agent_id, why_not or "the email could not be read")
                return False
            summary = (action or {}).get("summary") or f"Send an email: {mail['subject']}"[:300]
            action = {
                "tool": mail_action(mail), "text": render_mail(mail), "summary": summary[:300], "mail": mail
            }
            send_hash = mail_hash(mail)
        send_action = mail_action(action["mail"]) if send_hash else None
        if a.contact is not None and a.mail is None:
            # task 0067: a contact add/edit. As for email, Telegram shows and the approval binds
            # what the coordinator renders and hashes here, never the model's own action text.
            if a.kind != "approval":
                self._refuse(task_id, agent_id, "a contact change needs kind 'approval'")
                return False
            contact, why_not = check_contact(a.contact)
            if contact is None:
                self._refuse(task_id, agent_id, why_not or "the contact change could not be read")
                return False
            send_action = contact_action(contact)
            default = ("Add contact: " if contact["op"] == "add" else "Edit contact: ") + _name(
                contact.get("contact") or contact.get("before") or {}
            )
            summary = ((action or {}).get("summary") or default)[:300]
            action = {
                "tool": send_action, "text": render_contact(contact), "summary": summary, "contact": contact
            }
            send_hash = contact_hash(contact)
        elif a.contact is not None or (action or {}).get("tool") in CONTACT_ACTIONS and a.mail is None:
            self._refuse(
                task_id, agent_id, "a contact change needs the `contact` field alone (op add or update)"
            )
            return False
        if a.message is not None and a.mail is None and a.contact is None:
            # task 0109: a text. Telegram shows and the approval binds what the coordinator checks,
            # renders and hashes here (harbor-mac's own messages.send hash), never model text.
            if a.kind != "approval":
                self._refuse(task_id, agent_id, "a text needs kind 'approval'")
                return False
            from agent_harbor import messages_send as MSND

            with self.db.tx() as c0:
                person = MSND.resolve_person(c0, a.scope or "personal")
                msg, why_not = MSND.check_proposal(c0, person, a.scope or "personal", a.message)
            if msg is None:
                self._refuse(task_id, agent_id, why_not or "the text could not be read")
                return False
            who = msg.get("name") or msg.get("to") or "the group"
            summary = ((action or {}).get("summary") or f"Text {who}")[:300]
            text = MC.render(msg)[:MAX_ACTION_TEXT]
            action = {"tool": MC.ACTION, "text": text, "summary": summary, MC.KEY: msg}
            if a.resend_of:  # task 0143: only a real failed send of this exact text is a re-send
                with self.db.tx() as c0:
                    rs = MSND.resend_info(c0, a.resend_of, msg)
                if rs is not None:
                    action["resend"] = rs
            send_hash, send_action = MC.send_hash(msg), MC.ACTION
        elif a.message is not None or (action or {}).get("tool") == MC.ACTION and a.mail is None:
            self._refuse(
                task_id, agent_id, "a text needs the `message` field alone (harbor-messages propose)"
            )
            return False
        if a.tracker_items:
            if a.kind != "approval" or action is None:
                self._refuse(task_id, agent_id, "tracked actions go only on an approval card")
                return False
            with self.db.tx() as c0:
                named, why_not = tracker_named(c0, a.scope or "personal", list(a.tracker_items))
            if named is None:
                self._refuse(task_id, agent_id, why_not or "the tracked actions could not be read")
                return False
            action = {**action, "tracker": named}
        reason = check_request(a.question.strip(), options, bool(a.allow_free_text), a.kind, action)
        if reason is None and a.why and len(a.why) > MAX_WHY:
            reason = "the reason is too long"
        if reason is not None:
            self._refuse(task_id, agent_id, reason)
            return False
        if a.kind == "approval":
            free_text = False  # an approval is Approve/Reject on the exact payload, nothing else
            options = []
        else:
            free_text = bool(a.allow_free_text)
        question = a.question.strip()
        phash = payload_hash(task_id, a.kind, question, options, free_text, action)
        ahash = action_hash(action["tool"], action["text"]) if a.kind == "approval" else None
        # the session that called the tool, as the worker's risky hook recorded it (ask.session_id),
        # before the run's own report: after a lost-session retry they differ (review fix 11)
        session = a.session_id or report.get("session_id")
        now_dt = self.db.clock()
        conv = self.db.conversation(t["conversation_id"])
        with self.db.tx() as c:
            # a previous open question of this task (should not exist) is superseded
            c.execute(
                "UPDATE ask_request SET status='cancelled'"
                " WHERE task_id=? AND status IN ('pending','answered')",
                (task_id,),
            )
            cur = c.execute(
                "INSERT INTO ask_request (task_id, execution_id, conversation_id, agent_id, caller, scope,"
                " kind, question, options, free_text, why, action, payload_hash, action_hash, session_id,"
                " send_hash, send_action, status, created_at, expires_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?)",
                (
                    task_id,
                    info.get("execution_id"),
                    t["conversation_id"],
                    agent_id,
                    (a.caller or agent_id)[:60],
                    (a.scope or "personal")[:100],
                    a.kind,
                    question,
                    json.dumps(options, ensure_ascii=False),
                    1 if free_text else 0,
                    (a.why or "").strip() or None,
                    _canon(action) if action else None,
                    phash,
                    ahash,
                    session,
                    send_hash,
                    send_action,
                    self.db.now(),
                    iso(now_dt + timedelta(seconds=self.ttl_s())),
                ),
            )
            ask_id = int(cur.lastrowid)
            # parked: the execution is already completed (lease released); the task waits for him
            c.execute(
                "UPDATE task SET status=?, updated_at=? WHERE task_id=?",
                (PARKED_STATUS, self.db.now(), task_id),
            )
            row = c.execute("SELECT * FROM ask_request WHERE ask_id=?", (ask_id,)).fetchone()
            text = self._pilot(question_text(row, agent_label(agent_id)))
            oid = self.db.enqueue_outbound(
                conv["chat_id"],
                conv["message_thread_id"] or None,
                text,
                conv["conversation_id"],
                task_id,
                OUT_KIND,
                reply_markup=buttons(row),
            )
            c.execute("UPDATE ask_request SET outbound_id=? WHERE ask_id=?", (oid, ask_id))
            self.db.audit(
                agent_id,
                "ask.create",
                "ok",
                entity=f"ask:{ask_id}",
                metadata={
                    "task": task_id,
                    "kind": a.kind,
                    "hash": phash[:16],
                    "session": bool(session),
                    "mail_send": (
                        send_hash[:16]
                        if send_hash and send_action in (MAIL_ACTION, MAIL_HTML_ACTION)
                        else None
                    ),
                    "contact_change": (
                        send_hash[:16] if send_hash and send_action in CONTACT_ACTIONS else None
                    ),
                    "text_send": send_hash[:16] if send_hash and send_action == MC.ACTION else None,
                },
            )
        return True

    def _pilot(self, text: str) -> str:
        from agent_harbor.agents import pilot_says

        return pilot_says(text)

    def _refuse(self, task_id: int, agent_id: str, reason: str) -> None:
        from agent_harbor.coordinator.service import agent_label

        self.db.audit(
            agent_id, "ask.refused", "refused", entity=f"task:{task_id}", metadata={"reason": reason}
        )
        self.co.reply_in_task_topic(
            task_id, f"{agent_label(agent_id)} tried to ask you something, refused: {reason}."
        )

    # ---- answer ------------------------------------------------------------------------------------

    def answer(
        self,
        user_id: int | None,
        chat_id: int | None,
        chat_type: str | None,
        ask_id: int,
        code: str | None,
        hprefix: str | None,
        text: str | None = None,
    ) -> tuple[str, bool]:
        """One button press (code + hash prefix) or one free-text answer (text). Returns (note for
        The owner, accepted). Every refusal is audited; nothing changes unless all checks pass."""
        from agent_harbor.coordinator.service import agent_label

        actor = f"telegram:{user_id}"
        row = self.row(ask_id)
        if row is None:
            self.db.audit(actor, "ask.answer", "rejected", metadata={"reason": "no such question"})
            return "Unknown question.", False
        ent = f"ask:{ask_id}"
        if user_id not in answerers(self.cfg, row["scope"]) or chat_type != "private" or chat_id != user_id:
            self.db.audit(
                actor, "ask.answer", "rejected", entity=ent, metadata={"reason": "user not allowed"}
            )
            return "Not allowed.", False
        if code == "d":  # task 0143: [Details] shows the exact payload; the card stays unanswered
            return self._details(row, actor, hprefix)
        if text is not None and looks_like_secret(text, row["question"]):
            self.db.audit(
                actor, "ask.answer", "rejected", entity=ent, metadata={"reason": "looks like a secret"}
            )
            return "That looks like a password or key, so it was not sent. Never send secrets here.", False
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM ask_request WHERE ask_id=?", (ask_id,)).fetchone()
            action = json.loads(row["action"]) if row["action"] else None
            expected = payload_hash(
                row["task_id"],
                row["kind"],
                row["question"],
                json.loads(row["options"]),
                bool(row["free_text"]),
                action,
            )
            if row["payload_hash"] != expected or (hprefix is not None and not expected.startswith(hprefix)):
                self.db.audit(
                    actor, "ask.answer", "rejected", entity=ent, metadata={"reason": "hash mismatch"}
                )
                return "This button does not match the question; nothing done.", False
            if row["status"] != "pending":
                self.db.audit(
                    actor,
                    "ask.answer",
                    "rejected",
                    entity=ent,
                    metadata={"reason": f"already {row['status']}"},
                )
                return f"Already {row['status']}; each question takes one answer.", False
            if self.db.now() >= row["expires_at"]:
                self._expire(c, row)
                row = c.execute("SELECT * FROM ask_request WHERE ask_id=?", (ask_id,)).fetchone()
                if row["status"] != "pending":  # a takeover whose viewer session is live still waits
                    return "This question expired.", False
            t = c.execute("SELECT * FROM task WHERE task_id=?", (row["task_id"],)).fetchone()
            if t is None or t["status"] != PARKED_STATUS:
                c.execute("UPDATE ask_request SET status='cancelled' WHERE ask_id=?", (ask_id,))
                self.db.audit(
                    actor, "ask.answer", "rejected", entity=ent, metadata={"reason": "task not waiting"}
                )
                return "That task is no longer waiting.", False
            choice, answer = None, None
            if code == "x":
                c.execute(
                    "UPDATE ask_request SET status='cancelled', answered_by=?, answered_at=? WHERE ask_id=?",
                    (actor, self.db.now(), ask_id),
                )
                if row["kind"] == "takeover":  # task 0110 (B2): the grant closes as stopped
                    from agent_harbor.browser import takeover as BT

                    BT.on_stop(self, c, row)
                self.db.cancel_task(row["task_id"], actor=actor)
                self.db.audit(actor, "ask.answer", "stopped", entity=ent)
                self.co.reply_in_task_topic(row["task_id"], "Stopped. The task will not continue.")
                return "Task stopped.", True
            if row["kind"] == "takeover":
                # task 0110 (B2): [Skip] resumes the run without the site; nothing else is a button
                # here ([Take over] is a web_app button, [Hand back] comes from the viewer)
                if text is not None:
                    return "This card takes a button, not text.", False
                if code != "o0":
                    return "Unknown button.", False
                from agent_harbor.browser import takeover as BT

                return BT.answer_skip(self, c, row, actor)
            if code == "c" and MC.is_text_card(row):  # task 0109: [Edit]
                return "Reply to the text card with the new text; you get a new card to check.", False
            if code == "c":
                if not is_mail_approval(row):
                    return "Unknown button.", False
                return "Reply to the email card with what you would change.", False
            if text is not None and MC.is_text_card(row):
                # task 0109: [Edit] = his reply is the new text, exactly as written: a new card for
                # the same recipient and service (new payload, new hash). This card is cancelled,
                # nothing is sent, the task stays parked on the new card.
                # review r2 minor: his words exactly (no strip, no clip); the 1,000-character rule
                # applies to what he typed (check_proposal refuses a longer text, card unchanged)
                if not text.strip():
                    return "Empty answer.", False
                if len(text) > MC.MAX_BODY:
                    return (
                        f"That text is longer than {MC.MAX_BODY} characters ({len(text)}); the old card "
                        "still stands.",
                        False,
                    )
                new = MC.edited(row, text)
                if new is None:
                    return "Empty answer.", False
                info = {"task_id": row["task_id"], "execution_id": None}
                if not self.park(row["agent_id"], info, {"ask": new}):
                    return "That text cannot be sent (see the note); the old card still stands.", False
                self.db.audit(actor, "ask.answer", "edited", entity=ent, metadata={"task": row["task_id"]})
                return "New card posted; check it and tap Send.", True
            if text is not None and is_mail_approval(row):
                # task 0070: a reply to an email card = "change it like this": a rejection of
                # this exact email (nothing is sent), the text goes back to the session to redraft
                change = text.strip()[: MAX_ANSWER - len(CHANGE_PREFIX)]
                if not change:
                    return "Empty answer.", False
                choice, answer = "reject", CHANGE_PREFIX + change
            elif text is not None:
                if not row["free_text"]:
                    return "This question takes a button, not text.", False
                answer = text.strip()[:MAX_ANSWER]
                if not answer:
                    return "Empty answer.", False
            elif code in ("a", "r"):
                if row["kind"] != "approval":
                    return "Unknown button.", False
                choice = "approve" if code == "a" else "reject"
                answer = "approved" if code == "a" else "rejected"
            elif code and code.startswith("o"):
                opts = json.loads(row["options"])
                i = int(code[1:])
                if row["kind"] != "question" or i >= len(opts):
                    return "Unknown button.", False
                choice, answer = opts[i], opts[i]
            else:
                return "Unknown button.", False
            now = self.db.now()
            cur = c.execute(
                "UPDATE ask_request SET status='answered', answer=?, answer_choice=?, answered_by=?,"
                " answered_at=? WHERE ask_id=? AND status='pending'",
                (answer, choice, actor, now, ask_id),
            )
            if cur.rowcount != 1:
                return "Already answered.", False
            if choice == "reject" and MC.is_text_card(row) and MC.is_reply_task(t):
                # review r2 minor: [No] on a triage or /texts reply card. Nothing to send and no
                # session to tell: the coordinator closes the task itself (no model run).
                c.execute(
                    "UPDATE task SET status='completed', needs_attention=0, attention_reason=NULL,"
                    " updated_at=? WHERE task_id=?",
                    (now, row["task_id"]),
                )
                self.db.audit(
                    actor, "ask.answer", "ok", entity=ent,
                    metadata={"task": row["task_id"], "choice": choice, "closed": True},
                )
                tracker_answer(c, row, choice, answer, actor)
                self.co.reply_in_task_topic(row["task_id"], "Not sent. The text card is closed.")
                return "Not sent.", True
            # back to the queue, for the worker that holds the Claude session
            c.execute(
                "UPDATE task SET status='queued', target_agent=?, needs_attention=0, attention_reason=NULL,"
                " updated_at=? WHERE task_id=?",
                (row["agent_id"], now, row["task_id"]),
            )
            self.db.wake_lanes()  # task 0130: the chat lane's long-poll takes it at once (after COMMIT)
            self.db.audit(
                actor,
                "ask.answer",
                "ok",
                entity=ent,
                metadata={"task": row["task_id"], "choice": choice, "free_text": text is not None},
            )
            if choice == "reject" and is_mail_approval(row):
                self._profile_correction(c, row, answer, actor)
            if row["kind"] == "approval" and choice in ("approve", "reject"):
                # round 2 (0118 b): every approval card (engine action, email, contact, text) moves
                # the Family Action Tracker item it links; one shared place, never per agent
                tracker_answer(c, row, choice, answer, actor)
            who = agent_label(row["agent_id"])
            shown = answer if choice is not None else "your reply"
            if answer.startswith(CHANGE_PREFIX) and choice == "reject":
                shown = "your change"
                if not isinstance(json.loads(row["action"] or "{}").get("mail"), dict):
                    # the email path's own reply (no session to redraft it): not sent, noted
                    self.co.reply_in_task_topic(
                        row["task_id"],
                        "Not sent. Your change is noted for your profile; ask Shelly in chat if you "
                        "still want to reply.",
                    )
                    return "Not sent; change noted.", True
            self.co.reply_in_task_topic(row["task_id"], f"Sent {shown} to {who}; the task resumes.")
        return f"Sent to {who}.", True

    def _details(self, row, actor: str, hprefix: str | None) -> tuple[str, bool]:
        """Task 0143: post the exact payload of a plain approval card in its topic. Read-only: the
        card keeps its buttons and its single-use answer."""
        ent = f"ask:{row['ask_id']}"
        if not is_plain_approval(row) or not hprefix or not str(row["payload_hash"]).startswith(hprefix):
            self.db.audit(actor, "ask.details", "rejected", entity=ent, metadata={"reason": "no details"})
            return "No details for this card.", False
        conv = self.db.conversation(row["conversation_id"]) if row["conversation_id"] else None
        if conv is None:
            return "No details for this card.", False
        self.db.enqueue_outbound(
            conv["chat_id"],
            conv["message_thread_id"] or None,
            self._pilot(details_text(row)),
            conv["conversation_id"],
            row["task_id"],
            "coordinator",
        )
        self.db.audit(actor, "ask.details", "ok", entity=ent)
        return "Details posted below.", False

    def _profile_correction(self, c, row, answer: str, actor: str) -> None:
        """Task 0070: a rejected or changed email draft is a correction for the person's profile
        (fed to the next weekly learning run). Never fails the answer."""
        from agent_harbor import profile as PF

        try:
            person = PF.person_of_scope(c, row["scope"])
            if person is None:
                return
            change = answer.startswith(CHANGE_PREFIX)
            PF.add_correction(
                c,
                person,
                "mail_change" if change else "mail_reject",
                answer[len(CHANGE_PREFIX):] if change else "",
                mail_draft_text(row),
                created_by=actor,
                task_id=row["task_id"],
                ask_id=row["ask_id"],
                now=self.db.now(),
            )
        except Exception:  # noqa: BLE001 - the answer itself must go through
            log.exception("profile correction for ask %s not recorded", row["ask_id"])

    def pending_in(self, conversation_id: int, reply_to_message_id: int | None):
        """The question a free-text message answers: the one it replies to, else the only pending
        question in that topic (two or more pending: only an explicit reply counts)."""
        r = self.replied(conversation_id, reply_to_message_id)
        if r is not None:
            return r
        rows = self.pending_text(conversation_id)
        return rows[0] if len(rows) == 1 else None

    def replied(self, conversation_id: int, reply_to_message_id: int | None):
        """The question whose Telegram message this text replies to (any status), or None."""
        if reply_to_message_id is None:
            return None
        return self.db.one(
            "SELECT a.* FROM ask_request a JOIN outbound_message o ON o.id = a.outbound_id"
            " WHERE o.telegram_message_id=? AND a.conversation_id=?",
            (int(reply_to_message_id), int(conversation_id)),
        )

    def pending_text(self, conversation_id: int) -> list:
        return self.db.query(
            "SELECT * FROM ask_request WHERE conversation_id=? AND status='pending' AND free_text=1",
            (int(conversation_id),),
        )

    # ---- expiry --------------------------------------------------------------------------------

    def _expire(self, c, row) -> None:
        if row["kind"] == "takeover":  # task 0110 (B2): an expired takeover resumes, never fails
            from agent_harbor.browser import takeover as BT

            BT.expire(self, c, row)
            return
        c.execute(
            "UPDATE ask_request SET status='expired' WHERE ask_id=? AND status='pending'", (row["ask_id"],)
        )
        t = c.execute("SELECT status FROM task WHERE task_id=?", (row["task_id"],)).fetchone()
        if t is not None and t["status"] == PARKED_STATUS:
            c.execute(
                "UPDATE task SET status='failed', error=?, updated_at=? WHERE task_id=?",
                (f"question #{row['ask_id']} expired unanswered", self.db.now(), row["task_id"]),
            )
            self.co.reply_in_task_topic(
                row["task_id"],
                f'The question "{row["question"][:80]}" expired unanswered; the task stopped. '
                "Ask again in this topic if it still matters.",
            )
            self._expiry_failure(row)
        self.db.audit("coordinator", "ask.expire", "ok", entity=f"ask:{row['ask_id']}")

    def _expiry_failure(self, row) -> None:
        """Round 2 (0118 d): the task an expired question stopped gets its run_failure row (record
        only: no replan re-asks him). Never fails the expiry."""
        try:
            from agent_harbor import failures

            t = self.db.task(row["task_id"])
            info = {
                "task_id": row["task_id"],
                "execution_id": None,
                "conversation_id": row["conversation_id"],
                "kind": t["kind"] if t is not None else None,
            }
            failures.coordinator_failed(
                self.co,
                row["agent_id"],
                info,
                f"question #{row['ask_id']} expired unanswered",
                None,
                record_only=True,
            )
        except Exception:  # noqa: BLE001
            log.exception("expiry failure row for ask %s not written", row["ask_id"])

    def expire_due(self) -> int:
        """Periodic (Coordinator.maintenance)."""
        rows = self.db.query(
            "SELECT * FROM ask_request WHERE status='pending' AND expires_at <= ?", (self.db.now(),)
        )
        for r in rows:
            with self.db.tx() as c:
                self._expire(c, r)
        return len(rows)

    # ---- risky-actions report ---------------------------------------------------------------------

    def report_risky(self, agent_id: str, info: dict, report: dict | None) -> int:
        """Matches of the risky-actions hook in this run: audited, and one Pilot line in the task's
        topic (lighter than an incident; the design notes). Returns how many."""
        from agent_harbor.coordinator.service import agent_label
        from agent_harbor.worker.audit_hook import redact

        raw = (report or {}).get("risky")
        if not isinstance(raw, list) or not raw:
            return 0
        matches = []
        for m in raw[:50]:
            try:
                matches.append(RiskyMatchIn.model_validate(m))
            except Exception:  # noqa: BLE001 - one bad entry is skipped
                continue
        if not matches:
            return 0
        task_id = int(info["task_id"])
        for m in matches:
            self.db.audit(
                agent_id,
                "risky.match",
                m.decision,
                entity=f"task:{task_id}",
                metadata={
                    "rule": m.rule,
                    "mode": m.mode,
                    "tool": m.tool,
                    "excerpt": redact(m.excerpt or "")[:200],
                },
            )
        # The Telegram line names the rule and the tool only, never the command excerpt: redaction is
        # best effort and a missed secret must not reach a chat. The excerpt is in the audit row.
        lines = []
        for m in matches[:5]:
            verb = {"blocked": "blocked", "allowed-by-approval": "approved, ran"}.get(m.decision, "logged")
            lines.append(f"- {m.title or m.rule} [{m.rule}] ({verb}): {m.tool or '?'}")
        more = f"\n(+{len(matches) - 5} more, see the audit log)" if len(matches) > 5 else ""
        self.co.reply_in_task_topic(
            task_id,
            f"risky-actions check on {agent_label(agent_id)}'s run:\n" + "\n".join(lines) + more,
        )
        return len(matches)
