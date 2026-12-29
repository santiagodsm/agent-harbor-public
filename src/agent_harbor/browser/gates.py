"""The browser action gate (the design notes, 13 step 3; task 0110 B2).

Runs inside the browser host before every click, type and select (host.op_act calls
`check(person, scope, task_id, op, target, page, grant)` through guard.gate_fn, replacing B1's
fail-closed `default_gate`). Plain code, no model. Answer: None = the action may run, else the
exact action text an approval must bind to (`browser click "Place order" on shop.example/checkout,
total shown: USD 42.10`); the host then refuses with "needs approval".

What needs an approval (risky item 2 spend money, item 6 account changes, item 1 send):
- spend: pay, buy, place order, checkout, book, reserve, subscribe, confirm purchase, start trial,
  donate (English and Spanish; guard.SPEND_WORDS) in the element name, link or form action; any
  click on a button of a checkout / payment / billing page; any action on a page with card fields
  (`autocomplete=cc-*`, reported by the driver);
- account changes: settings, password, delete account (guard.SETTINGS_WORDS) in the element, and a
  save / update / delete button on a settings, account, security or password page or form;
- send: send, submit message, post, publish (guard.SEND_WORDS) on an element, and a submit button
  of a contact, message, comment or reply form;
- downloads: a "download" element or a link to a file (.exe, .dmg, .pkg, .zip, .pdf, ...).

Page text is T3 (data written by others). It can only make the gate stricter: element names are
normalized first (NFKC, zero-width and other format characters removed, whitespace collapsed,
case folded), so "Pl​ace order" or a full-width "Ｂｕｙ" still match. Nothing on a page can open
the gate: the only way through is an approval the owner tapped, read from `ask_request` here.

The approval (design 8): the model asks with kind `approval`, action {"tool": "browser", "text":
<exact text>}; AskDesk stores `action_hash("browser", text)` bound to the payload hash. This gate
recomputes the text from the live page, then looks for an approved row of THIS task and scope
(answered by an answerer of the scope, payload hash intact, answered at most APPROVAL_TTL_S ago,
`send_used_at` NULL) with that hash, and marks it used in the same statement: single use. A
changed total or element is a different text, so a new approval. A takeover or watch grant
(browser_grant) is never an approval: a purchase step stays `ask` after a hand back. The `grant`
argument (api.act(grant=)) is only a hint naming the ask id; it never opens the gate by itself.
Any database error fails closed (the action needs approval).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from agent_harbor.browser import guard, paths

log = logging.getLogger("agent_harbor.browser.gates")

TOOL = "browser"  # the approval's action.tool
APPROVAL_TTL_S = 45 * 60  # an approval is good for the resumed run (same as an email approval)
DB_TIMEOUT_S = 3.0
MAX_NAME = 120

SAVE_WORDS = (
    "save", "save changes", "update", "apply", "confirm", "delete", "remove", "change", "submit",
    "guardar", "guardar cambios", "actualizar", "aplicar", "confirmar", "eliminar", "borrar", "cambiar",
)  # fmt: skip
DOWNLOAD_WORDS = ("download", "descargar", "descarga")
DOWNLOAD_EXT = (
    ".exe", ".dmg", ".pkg", ".msi", ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz",
    ".iso", ".apk", ".app", ".jar", ".sh", ".command", ".pdf", ".doc", ".docx", ".xls", ".xlsx",
    ".csv", ".ics", ".vcf", ".mobileconfig",
)  # fmt: skip
CHECKOUT_PATH = re.compile(
    r"/(?:checkout|check-out|payment|payments|pay|billing|purchase|place-?order|order/(?:confirm|review|"
    r"submit)|cart/checkout|pago|pagar|finalizar-compra)(?:/|$|\.)",
    re.IGNORECASE,
)
SETTINGS_PATH = re.compile(
    r"/(?:settings|account|accounts|security|password|preferences|profile/edit|configuracion|"
    r"configuraci%c3%b3n|ajustes|cuenta|seguridad)(?:/|$|\.)",
    re.IGNORECASE,
)
SEND_PATH = re.compile(
    r"/(?:contact|message|messages|comment|comments|reply|post|chat|feedback)(?:/|$|\.)", re.I
)


def _rx(words) -> re.Pattern:
    alts = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(r"(?<![\w])(" + alts + r")(?![\w])", re.IGNORECASE)


SPEND_RX = _rx(guard.SPEND_WORDS)
SETTINGS_RX = _rx(guard.SETTINGS_WORDS)
SEND_RX = _rx(guard.SEND_WORDS)
SAVE_RX = _rx(SAVE_WORDS)
DOWNLOAD_RX = _rx(DOWNLOAD_WORDS)
# "Unsubscribe" / "Confirm unsubscribe" on a /preferences page is not an account change (the
# unsubscribe fallback, unsubscribe.py); the word lists above still apply to such a button
UNSUB_RX = _rx(("unsubscribe", "darse de baja", "darme de baja", "cancelar suscripción", "desuscribir",
                "desuscribirse", "opt out", "opt-out"))  # fmt: skip

_db_path: Path | None = None
_clock = None  # tests: a callable returning an aware datetime (the coordinator's fake clock)


def set_clock(fn) -> None:
    global _clock
    _clock = fn


def set_db(path: Path | None) -> None:
    """Tests point the approval lookup at their database; None = <HARBOR_HOME>/data/agent.sqlite."""
    global _db_path
    _db_path = Path(path) if path else None


def db_path() -> Path:
    return _db_path or paths.db_file(paths.home())


# ---- normalizing page text (T3) -------------------------------------------------------------------


def norm(s) -> str:
    """NFKC, format characters (zero-width, bidi marks) removed, controls to spaces, whitespace
    collapsed, case folded. What the word lists are matched against."""
    s = unicodedata.normalize("NFKC", str(s or ""))
    out = []
    for ch in s:
        cat = unicodedata.category(ch)
        if cat == "Cf":
            continue
        out.append(" " if cat in ("Cc", "Zl", "Zp") else ch)
    return " ".join("".join(out).split()).casefold()


def shown_name(target: dict) -> str:
    """The element name as it goes into the action text: one line, no controls or format
    characters, at most MAX_NAME characters, quotes made plain (it sits inside "...")."""
    s = unicodedata.normalize("NFKC", str(target.get("name") or target.get("text") or ""))
    s = "".join(" " if unicodedata.category(ch) in ("Cc", "Zl", "Zp") else ch for ch in s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Cf")
    return " ".join(s.replace('"', "'").split())[:MAX_NAME]


def _path(u: str) -> str:
    try:
        return urlsplit(str(u or "")).path or ""
    except ValueError:
        return ""


def _clicky(target: dict) -> bool:
    """A button-like element (a click on it submits or commits something)."""
    tag = str(target.get("tag") or "").lower()
    role = str(target.get("role") or "").lower()
    typ = str(target.get("type") or "").lower()
    return tag == "button" or role in ("button", "menuitem") or typ in ("submit", "image")


def _unsub(name: str, page_path: str) -> bool:
    return bool(UNSUB_RX.search(name) or re.search(r"unsub|opt-?out|/baja", page_path, re.IGNORECASE))


def classify(op: str, target: dict, page: dict) -> str | None:
    """'spend' | 'settings' | 'send' | 'download' | None."""
    target = target if isinstance(target, dict) else {}
    page = page if isinstance(page, dict) else {}
    name = norm(" ".join(str(target.get(k) or "") for k in ("name", "text", "value_label")))
    href = str(target.get("href") or "")
    form = str(target.get("form_action") or "")
    # the element's own words plus the words of its form's action path ("/place-order" ->
    # "place order"); a link's path is not used for words ("/books/12" is not a booking)
    where = norm(name + " " + _path(form).replace("-", " ").replace("_", " ").replace("/", " "))
    ac = str(target.get("autocomplete") or "").lower()
    if page.get("card_fields") or ac.startswith("cc-") or " cc-" in f" {ac}":
        return "spend"
    if SPEND_RX.search(where):
        return "spend"
    if SETTINGS_RX.search(where):
        return "settings"
    page_path = _path(page.get("url") or "") or "/" + str(page.get("site_path") or "").split("/", 1)[-1]
    clicky = op == "click" and _clicky(target)
    if clicky and (CHECKOUT_PATH.search(page_path) or CHECKOUT_PATH.search(_path(form))):
        return "spend"
    if (
        (clicky or op == "select")
        and SAVE_RX.search(name)
        and not _unsub(name, page_path)
        and (SETTINGS_PATH.search(page_path) or SETTINGS_PATH.search(_path(form)))
    ):
        return "settings"
    if op == "click" and SEND_RX.search(name):
        return "send"
    if (
        clicky
        and str(target.get("type") or "").lower() == "submit"
        and (SEND_PATH.search(_path(form)) or SEND_PATH.search(page_path))
    ):
        return "send"
    if op == "click" and (DOWNLOAD_RX.search(name) or _path(href).lower().endswith(DOWNLOAD_EXT)):
        return "download"
    return None


def action_text(op: str, target: dict, page: dict) -> str:
    """The exact text an approval binds to (B1's guard.action_text shape, name cleaned)."""
    where = str(page.get("site_path") or "")
    total = page.get("total")
    s = f'browser {op} "{shown_name(target)}" on {where}'
    if total:
        s += f", total shown: {' '.join(str(total).split())[:60]}"
    return s


# ---- approvals -----------------------------------------------------------------------------------


def _answerers(scope: str) -> set[str]:
    from agent_harbor import ask
    from agent_harbor.config import AUTHORIZED_USER_ID

    return {
        f"telegram:{u}" for u in ask.answerers(SimpleNamespace(authorized_user_id=AUTHORIZED_USER_ID), scope)
    }


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def use_approval(scope: str, task_id, text: str, *, ask_id=None, now: datetime | None = None) -> int | None:
    """The ask id of an approved, unused approval of this task and scope for exactly `text`,
    marked used now; None if there is none (or anything is wrong: fail closed)."""
    from agent_harbor import ask

    if not isinstance(task_id, int) or isinstance(task_id, bool):
        return None  # in-process callers without a task (the unsubscribe flow) never get approvals
    p = db_path()
    if not p.is_file():
        return None
    now = now or (_clock() if _clock is not None else datetime.now(UTC))
    h = ask.action_hash(TOOL, text)
    try:
        c = sqlite3.connect(str(p), timeout=DB_TIMEOUT_S)
        try:
            c.row_factory = sqlite3.Row
            c.execute(f"PRAGMA busy_timeout={int(DB_TIMEOUT_S * 1000)}")
            sql = (
                "SELECT * FROM ask_request WHERE task_id=? AND kind='approval' AND answer_choice='approve'"
                " AND status IN ('answered','resumed') AND action_hash=? AND send_used_at IS NULL"
            )
            args: list = [task_id, h]
            if isinstance(ask_id, int) and not isinstance(ask_id, bool):
                sql += " AND ask_id=?"
                args.append(ask_id)
            for row in c.execute(sql + " ORDER BY ask_id DESC", args).fetchall():
                if not _valid(row, scope, text, now):
                    continue
                with c:
                    cur = c.execute(
                        "UPDATE ask_request SET send_used_at=? WHERE ask_id=? AND send_used_at IS NULL",
                        (_iso(now), row["ask_id"]),
                    )
                if cur.rowcount == 1:
                    return int(row["ask_id"])
        finally:
            c.close()
    except sqlite3.Error as e:
        log.warning("browser approval lookup failed (%s): the action needs approval", type(e).__name__)
    return None


def _valid(row, scope: str, text: str, now: datetime) -> bool:
    from agent_harbor import ask

    try:
        if row["scope"] != scope or row["answered_by"] not in _answerers(scope):
            return False
        action = json.loads(row["action"] or "null")
        if not isinstance(action, dict) or action.get("tool") != TOOL or action.get("text") != text:
            return False
        expected = ask.payload_hash(
            row["task_id"], row["kind"], row["question"], json.loads(row["options"] or "[]"),
            bool(row["free_text"]), action,
        )  # fmt: skip
        if row["payload_hash"] != expected:
            return False
        answered = datetime.fromisoformat(str(row["answered_at"]).replace("Z", "+00:00"))
        return now - answered <= timedelta(seconds=APPROVAL_TTL_S)
    except (ValueError, TypeError, KeyError, IndexError):
        return False


# ---- the hook --------------------------------------------------------------------------------------


def check(person: str, scope: str, task_id, op: str, target: dict, page: dict, grant=None) -> str | None:
    """B1's gate hook (guard.gate_fn): None = go ahead, else the exact action text to approve."""
    target = target if isinstance(target, dict) else {}
    page = page if isinstance(page, dict) else {}
    kind = classify(op, target, page)
    if kind is None:
        return None
    text = action_text(op, target, page)
    hint = grant.get("ask_id") if isinstance(grant, dict) and not grant.get("mode") else None
    used = use_approval(scope, task_id, text, ask_id=hint)
    if used is not None:
        log.info("browser %s approved once by ask %s (%s)", op, used, kind)
        return None
    return text


def approval_hint(text: str) -> str:
    """What the model is told to ask with (api.act appends it to a "needs approval" answer)."""
    return (
        'Ask Owner with ask_owner kind "approval", action {"tool": "browser", "text": '
        + json.dumps(text, ensure_ascii=False)
        + "} and a one-line summary, then end your turn. When he approves you are resumed and that exact "
        "action passes once; if the page changed (another total or button), it needs a new approval. A "
        "takeover is never an approval."
    )
