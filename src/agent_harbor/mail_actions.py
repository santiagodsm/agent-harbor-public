"""Mail actions as a shared catalog tool: auth verdict, junk, block, unsubscribe, delete (handoff
2026-10-29 section 5 item 2; contract by N0 0099, filled by X1 0103; the AppleScript side is H1's
harbor-mac 1.5). Ledger tables `mail_action`, `sender_block`, `unsubscribe_attempt` (0040).

Coordinator-safe: sqlite, pydantic and the standard library only. Nothing here starts a process,
opens a socket or reads the Mail store (CLAUDE.md Rule 1, tests/test_phase1_rule1.py). The work
that needs the worker (the raw headers, the one-click POST, harbor-mac) comes in through `ports`,
built by the worker (`agent_harbor.worker.mail_actions_worker`, the `harbor-mail` subcommands).

Two halves, one ledger format:
- The contract functions below (`auth`, `junk`, ... `delete`) run the whole action with the
  worker's ports. Their ledger rows are a "report" dict; with a sqlite connection `c` it is
  written at once (`write_report`), with `c=None` (the worker CLI, which has no database) it comes
  back in `Result.data["report"]` and the CLI hands it to the coordinator through the engine op of
  the same name (`report` argument), which writes it with the person, scope, caller and owner of
  the task (never from the report) and gives the [Undo] line.
- The engine ops (`engine_op`, called by EngineDesk.call on the coordinator) record what the
  worker reported, or, called without a report (the triage executor, an [Undo], a model call),
  queue the helper work as `outcome='queued'` rows the worker drains (`harbor-mail pending`, run
  first by every action subcommand) and reports back with `queued_id`.

The unsubscribe safety rule (binding, his OK 2026-10-29) is `verdict` + `unsubscribe_plan`:
- spam = unknown sender (no prior history) OR SPF/DKIM/DMARC not passing per the provider's own
  Authentication-Results (connectors/mail_headers.trusted_results; missing or unparsable = fail).
  Action: junk + block only; never unsubscribe, never touch a link, zero HTTP.
- legitimate = DMARC pass (or SPF and DKIM pass, aligned with the From domain) AND history (at
  least 2 earlier messages from the address or domain over 14+ days, or in Contacts, or he wrote
  to it). Unsubscribe only through List-Unsubscribe: RFC 8058 one-click (Post header One-Click,
  https URL, the passing DKIM signature covers List-Unsubscribe and List-Unsubscribe-Post), else
  mailto (an approval card through `harbor-mail send`), else, only when there is no header at all,
  the browser fallback (a link from the HTML source by code, never rendered, registrable domain
  equal to the From or DKIM d= domain, opened in a throwaway profile); while the browser is a stub
  the answer is NO_HEADER_LINE.
- Never open attachments, never render the body.

Delete: always an approval (action `mail.delete`, payload hash `delete_hash`, single use,
owner-checked); `autonomy.mail_delete` is fixed `ask`. Blocks are honoured by triage before the
model (`lease_filter`, one call in engine/email_path.py) and mirrored by a Mail rule
"Agent Harbor block: <address>". Switch `mail_actions`; engine-connectors.json
`mail_actions: false` is a hard off. Preview kind `mail_auth --message-id <id>` (no action).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import re
import sqlite3
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_harbor.awareness._contract import Result

log = logging.getLogger("agent_harbor.mail_actions")

AVAILABLE_OPS: frozenset[str] = frozenset(
    {
        "mail_auth",
        "mail_block_list",
        "mail_junk",
        "mail_unjunk",
        "mail_block",
        "mail_unblock",
        "mail_unsubscribe",
        "mail_delete",
    }
)
PREVIEW_KINDS: frozenset[str] = frozenset({"mail_auth"})
SWITCH = "mail_actions"
CONNECTOR_KEY = "mail_actions"  # engine-connectors.json hard off switch
VERDICTS = ("legitimate", "spam")
UNSUBSCRIBE_TIMEOUT_S = 10.0
HISTORY_MIN_MESSAGES = 2
HISTORY_MIN_DAYS = 14
HELPER_MIN = (1, 5, 0)  # harbor-mac with the mail junk/unjunk/delete/block/unblock handlers (H1)
RULE_PREFIX = "Agent Harbor block: "
DELETE_ACTION = "mail.delete"
NO_HEADER_LINE = "no unsubscribe header; I need the browser step"
UNDOABLE = ("junk", "block")
SPOOF_GUARD = "needs_ok: known sender, may be spoofed"  # mail_action.error of a held block
MAX_REASONS = 12
_ADDR = re.compile(r"^[^@\s<>,;:\"()\[\]\\]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}$")
_APPROVAL = re.compile(r"^(ask-[0-9]{1,12}|[A-Za-z0-9_-]{1,64})$")
_HOST = re.compile(r"^[a-z0-9.-]{1,253}$")


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def norm_address(a: str | None) -> str:
    return (a or "").strip().strip("<>").strip().lower()


def bare_id(message_id: str | None) -> str:
    """Message-IDs travel without angle brackets (preview args forbid them)."""
    return re.sub(r"\s+", "", str(message_id or "")).strip("<>")[:998]


def delete_hash(account: str, message_id: str) -> str:
    """harbor-mac 1.5's payload hash for `mail delete` (H1 must compute the same): sha256 of the
    canonical JSON {"account", "action": "mail.delete", "message_id"} (keys sorted, no spaces,
    UTF-8), message id without angle brackets."""
    body = {"account": str(account or ""), "action": DELETE_ACTION, "message_id": bare_id(message_id)}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


MOVE_ACTIONS = ("junk", "unjunk", "delete")
BLOCK_ACTIONS = ("block", "unblock")


def helper_input(
    action: str, *, account: str | None = None, message_id: str | None = None, address: str | None = None
) -> dict:
    """The `--input -` object for `harbor-mac mail <action>` (1.5). The helper is the contract: its
    keys are the helper's option names (`message-id`, `account`, `address`), nothing else (an
    unknown key is a usage error there). The helper derives the block rule name itself."""
    if action in BLOCK_ACTIONS:
        return {"address": norm_address(address)}
    if action not in MOVE_ACTIONS:
        raise ValueError(f"unknown mail action {action!r}")
    out = {"message-id": bare_id(message_id)}
    if account:
        out["account"] = str(account)
    return out


def action_hash(
    action: str, *, account: str | None = None, message_id: str | None = None, address: str | None = None
) -> str:
    """The helper's payload hash for this action: sha256 of the canonical JSON (keys sorted, no
    spaces, UTF-8) of {action, message_id, account} (junk, unjunk, delete) or {action, address}
    (block, unblock), action as `mail.<action>`."""
    if action == "delete":
        return delete_hash(account or "", message_id or "")
    if action in BLOCK_ACTIONS:
        body = {"action": f"mail.{action}", "address": norm_address(address)}
    elif action in MOVE_ACTIONS:
        body = {"account": str(account or ""), "action": f"mail.{action}", "message_id": bare_id(message_id)}
    else:
        raise ValueError(f"unknown mail action {action!r}")
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---- switches ------------------------------------------------------------------------------------


def connectors_path() -> Path:
    from agent_harbor.engine import executor as X

    if os.environ.get("HARBOR_ENGINE_CONNECTORS"):
        return Path(os.environ["HARBOR_ENGINE_CONNECTORS"])
    home = Path(os.environ.get("HARBOR_HOME") or Path.home() / "agent-harbor")
    return home / "config" / X.CONNECTORS_FILE


def off_reason() -> str | None:
    """Why mail actions are off right now, or None (on)."""
    from agent_harbor.awareness import switches as SW
    from agent_harbor.engine import executor as X

    if X.hard_off(connectors_path(), CONNECTOR_KEY):
        return "mail actions are off in engine-connectors.json"
    if not SW.default().enabled(SWITCH):
        return "mail actions are switched off"
    return None


# ---- the rule (pure) -----------------------------------------------------------------------------


def _domain(addr: str | None) -> str:
    a = (addr or "").strip().lower()
    return a.rsplit("@", 1)[1].rstrip(".>") if "@" in a else a.rstrip(".")


# Registrable-domain logic is duplicated from connectors/mail_headers.py on purpose: that module
# starts processes and opens sockets, so the coordinator side must not import it. The two copies
# are pinned equal by tests/test_mail_actions_x1.py.
_SECOND_LEVEL = frozenset(
    "co.uk org.uk ac.uk gov.uk com.mx org.mx gob.mx net.mx edu.mx com.au net.au org.au co.nz co.jp "
    "ne.jp or.jp com.br net.br org.br com.ar com.co com.pe com.es co.in co.za com.cn com.tw com.hk "
    "com.sg com.tr co.kr co.il".split()
)


def registrable(domain: str | None) -> str:
    d = (domain or "").strip().lower().rstrip(".")
    labels = [x for x in d.split(".") if x]
    if len(labels) <= 2:
        return ".".join(labels)
    if ".".join(labels[-2:]) in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def aligned(a: str | None, b: str | None) -> bool:
    ra, rb = registrable(a), registrable(b)
    return bool(ra) and ra == rb


def _results(facts: dict, name: str) -> list[dict]:
    v = facts.get(name)
    return [r for r in v if isinstance(r, dict)] if isinstance(v, list) else []


def _word(rs: list[dict]) -> str:
    return ",".join(sorted({str(r.get("result") or "?") for r in rs})) if rs else "missing"


def auth_check(facts: dict) -> tuple[bool, list[str]]:
    """DMARC pass (aligned header.from), or SPF and DKIM both pass and aligned with From."""
    dom = str(facts.get("sender_domain") or "")
    reasons: list[str] = []
    if not dom or int(facts.get("from_count") or 0) != 1:
        return False, ["From is missing or appears more than once"]
    dmarc, spf, dkim = _results(facts, "dmarc"), _results(facts, "spf"), _results(facts, "dkim")
    dm_ok = any(
        r.get("result") == "pass" and (not r.get("header.from") or aligned(r["header.from"], dom))
        for r in dmarc
    )
    spf_ok = any(
        r.get("result") == "pass" and aligned(_domain(r.get("smtp.mailfrom") or r.get("smtp.helo")), dom)
        for r in spf
    )
    dkim_ok = any(
        r.get("result") == "pass" and aligned(r.get("header.d") or _domain(r.get("header.i")), dom)
        for r in dkim
    )
    reasons.append(f"DMARC {_word(dmarc)}")
    reasons.append(
        f"SPF {_word(spf)}"
        + (
            ""
            if spf_ok or not spf
            else " (not aligned)"
            if any(r.get("result") == "pass" for r in spf)
            else ""
        )
    )
    reasons.append(
        f"DKIM {_word(dkim)}"
        + (
            ""
            if dkim_ok or not dkim
            else " (not aligned)"
            if any(r.get("result") == "pass" for r in dkim)
            else ""
        )
    )
    if not facts.get("trusted_methods"):
        reasons.append(f"no Authentication-Results from the provider ({facts.get('provider') or 'unknown'})")
    return dm_ok or (spf_ok and dkim_ok), reasons


def history_check(history: dict, received: float | None, in_contacts: bool | None) -> tuple[bool, list[str]]:
    count = int(history.get("count") or 0)
    oldest = history.get("oldest")
    days = None
    if received is not None and oldest is not None:
        days = (float(received) - float(oldest)) / 86400.0
    long_enough = days is not None and days >= HISTORY_MIN_DAYS
    by = history.get("by") or "address"
    reasons = [
        f"{count} earlier message{'s' if count != 1 else ''} from the {by}"
        + (f" over {int(days)} days" if days is not None and count else "")
    ]
    if in_contacts:
        reasons.append("the sender is in Contacts")
    if history.get("wrote_to"):
        reasons.append("Owner has written to this address")
    ok = (count >= HISTORY_MIN_MESSAGES and long_enough) or bool(in_contacts) or bool(history.get("wrote_to"))
    if not ok:
        reasons.append("unknown sender (not enough history)")
    return ok, reasons


def verdict(found: dict, in_contacts: bool | None = None) -> tuple[str, list[str]]:
    """`found`: mail_headers.lookup's result. -> ('legitimate' | 'spam', plain reasons)."""
    facts = found.get("facts") or {}
    a_ok, a_r = auth_check(facts)
    h_ok, h_r = history_check(found.get("history") or {}, found.get("date_received"), in_contacts)
    return ("legitimate" if a_ok and h_ok else "spam"), [r[:200] for r in (a_r + h_r)][:MAX_REASONS]


def signature_covers(facts: dict) -> bool:
    """The DKIM signature that PASSED (per the trusted results: header.d, and header.b when the
    provider gives it) signs List-Unsubscribe and List-Unsubscribe-Post (RFC 8058 section 4)."""
    sigs = [s for s in facts.get("signatures") or [] if isinstance(s, dict)]
    for r in _results(facts, "dkim"):
        if r.get("result") != "pass":
            continue
        d = str(r.get("header.d") or _domain(r.get("header.i"))).lower()
        b = str(r.get("header.b") or "")
        for s in sigs:
            if s.get("d") != d or (b and not str(s.get("b") or "").startswith(b)):
                continue
            h = set(s.get("h") or [])
            if "list-unsubscribe" in h and "list-unsubscribe-post" in h:
                return True
    return False


def mailto_mail(url: str) -> dict | None:
    """mailto:addr?subject=..&body=.. -> the exact plain message for `harbor-mail send`."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if u.scheme.lower() != "mailto":
        return None
    to = urllib.parse.unquote(u.path).strip()
    if not _ADDR.match(to):
        return None
    q = urllib.parse.parse_qs(u.query)

    def clean(v: str, n: int) -> str:
        return "".join(ch for ch in v if ch in "\n\t" or ord(ch) >= 0x20)[:n].strip()

    # a subject is one line: the helper refuses newlines in it
    raw_subject = " ".join((q.get("subject") or ["unsubscribe"])[0].split())
    subject = clean(raw_subject, 200) or "unsubscribe"
    body = clean((q.get("body") or ["unsubscribe"])[0], 1000) or "unsubscribe"
    return {"to": [to], "cc": [], "bcc": [], "subject": subject, "body": body, "from": ""}


def unsubscribe_plan(found: dict, verdict_: str) -> dict:
    """How to unsubscribe: {"method": one_click | mailto | browser | none, "url"?, "mail"?,
    "outcome"?, "reason"}. Pure: decides only, touches nothing."""
    facts = found.get("facts") or {}
    if verdict_ != "legitimate":
        return {"method": "none", "outcome": "skipped_spam", "reason": "spam: junk and block only"}
    if facts.get("list_unsubscribe_duplicated"):
        # review r1 should-fix 4: a second unsubscribe header can be added on top of a signed message
        return {
            "method": "none",
            "outcome": "refused",
            "reason": "the message has more than one unsubscribe header, so I can't tell which is real",
        }
    lu = facts.get("list_unsubscribe") or {}
    urls = [u for u in lu.get("urls") or [] if isinstance(u, str)]
    if facts.get("one_click"):
        https = [u for u in urls if u.lower().startswith("https://")]
        if https and signature_covers(facts):
            return {"method": "one_click", "url": https[0], "reason": "RFC 8058 one-click"}
    for m in lu.get("mailtos") or []:
        mail = mailto_mail(m)
        if mail is not None:
            return {"method": "mailto", "mail": mail, "reason": "mailto unsubscribe (needs his OK)"}
    if facts.get("list_unsubscribe_present"):
        why = "the header's link needs a web page, not one click" if urls else "the header has no usable link"
        if facts.get("one_click") and urls:
            why = "one-click header not signed by the passing DKIM signature, or not https"
        return {"method": "none", "outcome": "refused", "reason": why}
    link = found.get("html_link")
    if not link:
        return {"method": "browser", "outcome": "no_header", "reason": NO_HEADER_LINE}
    host = (urllib.parse.urlsplit(link).hostname or "").lower()
    doms = {registrable(facts.get("sender_domain"))} | {
        registrable(r.get("header.d")) for r in _results(facts, "dkim") if r.get("result") == "pass"
    }
    if registrable(host) not in {d for d in doms if d}:
        return {
            "method": "none",
            "outcome": "refused",
            "reason": "the page link is not on the sender's domain",
        }
    return {"method": "browser", "url": link, "reason": "no header: the page link from the HTML source"}


# ---- the ledger ----------------------------------------------------------------------------------


def _new_report() -> dict:
    return {"actions": [], "attempts": [], "blocks": [], "removed": []}


def write_report(
    c,
    report: dict,
    *,
    person: str,
    scope: str,
    caller: str,
    owner: str,
    origin: str = "chat",
    task_id: int | None = None,
) -> dict:
    """Write one report's rows (same transaction as the caller). Returns {"actions": [ids],
    "blocks": [ids], "attempts": [ids]}. person, scope, caller and owner are the caller's own,
    never from the report."""
    now = _now_iso()
    ids: dict = {"actions": [], "blocks": [], "attempts": [], "by_action": {}}
    origin = origin if origin in ("chat", "act", "triage", "replan", "command", "undo") else "chat"
    for a in report.get("actions") or []:
        if a.get("queued_id"):
            row = c.execute(
                "SELECT * FROM mail_action WHERE action_id=? AND person=? AND scope=? AND outcome='queued'",
                (int(a["queued_id"]), person, scope),
            ).fetchone()
            if row is None or row["action"] != a["action"]:
                raise ValueError(f"no queued {a.get('action')} {a.get('queued_id')}")
            undo = "available" if a["outcome"] == "done" and a["action"] in UNDOABLE else row["undo_state"]
            c.execute(
                "UPDATE mail_action SET outcome=?, error=?, undo_state=?, updated_at=?, done_at=?"
                " WHERE action_id=?",
                (
                    a["outcome"],
                    a.get("error"),
                    undo,
                    now,
                    now if a["outcome"] == "done" else None,
                    row["action_id"],
                ),
            )
            if row["action"] == "delete" and row["approval_id"] and a["outcome"] in ("done", "failed"):
                c.execute(
                    "UPDATE engine_approval SET used_at=? WHERE approval_id=? AND used_at IS NULL",
                    (now, row["approval_id"]),
                )
            aid = int(row["action_id"])
        else:
            undo = "available" if a["outcome"] in ("done",) and a["action"] in UNDOABLE else "none"
            if a["action"] == "block" and a["outcome"] in ("done", "helper_too_old", "failed", "queued"):
                undo = "available"  # the sender_block row is in force at once; [Undo] lifts it
            cur = c.execute(
                "INSERT INTO mail_action (caller, scope, owner, person, account, message_id, sender,"
                " sender_domain, action, verdict, reasons, level, approval_id, origin, task_id, outcome,"
                " error, undo_state, undo_of, idempotency_key, created_at, updated_at, done_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    caller,
                    scope,
                    owner,
                    person,
                    a.get("account") or "",
                    a.get("message_id"),
                    a.get("sender"),
                    a.get("sender_domain"),
                    a["action"],
                    a.get("verdict"),
                    json.dumps(list(a.get("reasons") or [])[:MAX_REASONS], ensure_ascii=False),
                    a.get("level"),
                    a.get("approval_id"),
                    a.get("origin") or origin,
                    task_id,
                    a["outcome"],
                    a.get("error"),
                    undo,
                    a.get("undo_of"),
                    a.get("key"),
                    now,
                    now,
                    now if a["outcome"] == "done" else None,
                ),
            )
            aid = int(cur.lastrowid)
        ids["actions"].append(aid)
        ids["by_action"].setdefault(a["action"], aid)
    for b in report.get("blocks") or []:
        addr = norm_address(b["address"])
        live = c.execute(
            "SELECT block_id FROM sender_block WHERE person=? AND scope=? AND address=? AND status='active'",
            (person, scope, addr),
        ).fetchone()
        if live is not None:
            ids["blocks"].append(int(live[0]))
            continue
        cur = c.execute(
            "INSERT INTO sender_block (caller, scope, owner, person, address, kind, reason, rule_name,"
            " mail_action_id, status, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?, 'active', ?, ?)",
            (
                caller,
                scope,
                owner,
                person,
                addr,
                b.get("kind") or "address",
                str(b.get("reason") or "")[:200],
                RULE_PREFIX + addr,
                ids["by_action"].get("block"),
                caller,
                now,
            ),
        )
        ids["blocks"].append(int(cur.lastrowid))
    for addr in report.get("removed") or []:
        c.execute(
            "UPDATE sender_block SET status='removed', removed_at=? WHERE person=? AND scope=? AND address=?"
            " AND status='active'",
            (now, person, scope, norm_address(addr)),
        )
    for t in report.get("attempts") or []:
        cur = c.execute(
            "INSERT INTO unsubscribe_attempt (caller, scope, owner, person, mail_action_id, message_id,"
            " sender_domain, verdict, method, url_host, status_code, outcome, reason, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                caller,
                scope,
                owner,
                person,
                ids["by_action"].get("unsubscribe"),
                t["message_id"],
                t.get("sender_domain"),
                t["verdict"],
                t["method"],
                t.get("url_host"),
                t.get("status_code"),
                t["outcome"],
                str(t.get("reason") or "")[:300],
                now,
            ),
        )
        ids["attempts"].append(int(cur.lastrowid))
    return ids


def _finish(
    c, report: dict, ok: bool, text: str, data: dict, *, person, scope, caller, owner, origin, task_id=None
) -> Result:
    data = {**data, "report": report}
    if isinstance(c, sqlite3.Connection):
        data["ledger"] = write_report(
            c,
            report,
            person=person,
            scope=scope,
            caller=caller or "agent",
            owner=owner or person,
            origin=origin,
            task_id=task_id,
        )
    return Result(ok, text, data)


def is_blocked(c, person: str, scope: str, address: str) -> bool:
    """True only for an active sender_block row of this person and scope (address, or its domain
    for a domain block)."""
    addr = norm_address(address)
    if not addr:
        return False
    dom = _domain(addr)
    try:
        row = c.execute(
            "SELECT 1 FROM sender_block WHERE person=? AND scope=? AND status='active' AND"
            " ((kind='address' AND address=?) OR (kind='domain' AND (address=? OR ? LIKE '%.' || address)))"
            " LIMIT 1",
            (person, scope, addr, dom, dom),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def blocked_senders(c, person: str, scope: str) -> tuple[list[str], list[str]]:
    """(addresses, domains) actively blocked for this person and scope."""
    try:
        rows = c.execute(
            "SELECT address, kind FROM sender_block WHERE person=? AND scope=? AND status='active'"
            " ORDER BY block_id LIMIT 2000",
            (person, scope),
        ).fetchall()
    except sqlite3.Error:  # an older schema: nothing is blocked
        return [], []
    return [r[0] for r in rows if r[1] == "address"], [r[0] for r in rows if r[1] == "domain"]


def lease_filter(c, person: str | None, scope: str, cfg: dict) -> dict:
    """The triage probe's ignore lists with the blocked senders added (engine/email_path.py, one
    call; `person` is the job owner, used when the scope names no profile person): a blocked
    sender's mail is filtered before any model sees it. Blocks already made keep filtering even
    while the switch is off (the safe direction); the switch stops new actions."""
    from agent_harbor import profile as PF

    person = PF.person_of_scope(c, scope) or person  # resolved once from the scope; owner fallback
    addrs, doms = blocked_senders(c, person or "", scope) if person else ([], [])
    out = {}
    own_s = [s for s in cfg.get("ignore_senders") or [] if isinstance(s, str)]
    own_d = [d for d in cfg.get("ignore_domains") or [] if isinstance(d, str)]
    if addrs or "ignore_senders" in cfg:
        out["ignore_senders"] = own_s + [a for a in addrs if a not in own_s]
    if doms or "ignore_domains" in cfg:
        out["ignore_domains"] = own_d + [d for d in doms if d not in own_d]
    return out


# ---- the contract functions (worker: `ports`) ----------------------------------------------------


def _helper_outcome(code: int, data: dict) -> tuple[str, str | None]:
    if code == 0 and data.get("ok", True):
        return "done", None
    err = str(data.get("error") or f"exit {code}")[:200]
    if code == 3 and err == "helper_too_old":
        return "helper_too_old", err
    return "failed", err


def _needs_setup(outcome: str, err: str | None) -> bool:
    return outcome == "helper_too_old" or (err or "") in ("not_installed", "not_authorized")


def _ctx_kw(kw: dict) -> dict:
    return {k: kw.get(k) for k in ("caller", "owner", "task_id")} | {"origin": kw.get("origin") or "chat"}


def _find(
    ports, account: str, message_id: str, want_html_link: bool = False
) -> tuple[dict | None, str | None]:
    try:
        return ports.lookup(account, bare_id(message_id), want_html_link=want_html_link), None
    except Exception as e:  # noqa: BLE001 - the port's error says why (not_found, timeout, store)
        return None, (getattr(e, "code", None) or type(e).__name__)


def _contacts(ports, found: dict) -> bool | None:
    try:
        return ports.contacts_has(((found.get("facts") or {}).get("sender")) or "")
    except Exception:  # noqa: BLE001 - Contacts unreadable: not in Contacts
        return None


def _judge(ports, found: dict) -> tuple[str, list[str]]:
    return verdict(found, _contacts(ports, found))


def known_sender(found: dict, in_contacts: bool | None) -> bool:
    """A sender he knows: in Contacts, any earlier mail from it, or he wrote to it. A spam verdict
    for a known sender may be a spoof of a real address, so its block waits for his OK (review r1
    should-fix 6, the owner's safe choice 2026-10-30)."""
    h = found.get("history") or {}
    return bool(in_contacts) or int(h.get("count") or 0) > 0 or bool(h.get("wrote_to"))


def auth(c, person: str, scope: str, *, account: str, message_id: str, ports=None, **kw) -> Result:
    """Verdict 'legitimate' | 'spam' with plain reasons; no action. Result.data {"verdict",
    "reasons", "sender", "sender_domain"}."""
    if ports is None:
        return Result(False, "the verdict is made in the worker: run harbor-mail auth", {"needs": "worker"})
    found, err = _find(ports, account, message_id)
    if found is None:
        return Result(False, f"could not read the message ({err})", {"error": err or "not_found"})
    v, reasons = _judge(ports, found)
    facts = found.get("facts") or {}
    data = {
        "verdict": v,
        "reasons": reasons,
        "sender": facts.get("sender"),
        "sender_domain": facts.get("sender_domain"),
        "account": found.get("account"),
    }
    report = _new_report()
    report["actions"].append(
        {
            "action": "auth",
            "account": found.get("account") or account,
            "message_id": bare_id(message_id),
            "sender": facts.get("sender"),
            "sender_domain": facts.get("sender_domain"),
            "verdict": v,
            "reasons": reasons,
            "outcome": "done",
        }
    )
    return _finish(
        c, report, True, f"{v}: " + "; ".join(reasons), data, person=person, scope=scope, **_ctx_kw(kw)
    )


def _helper(ports, cmd: str, params: dict, approval: str | None = None) -> tuple[int, dict]:
    try:
        return ports.helper(cmd, params, approval=approval)
    except Exception as e:  # noqa: BLE001 - reported as a failure, never raised
        return 7, {"ok": False, "error": type(e).__name__}


def _junk_row(ports, account, message_id, found, verdict_=None, reasons=None, level=None) -> dict:
    facts = (found or {}).get("facts") or {}
    acct = (found or {}).get("account") or account
    code, data = _helper(ports, "junk", helper_input("junk", account=acct, message_id=message_id))
    outcome, err = _helper_outcome(code, data)
    return {
        "action": "junk",
        "account": acct,
        "message_id": bare_id(message_id),
        "sender": facts.get("sender"),
        "sender_domain": facts.get("sender_domain"),
        "verdict": verdict_,
        "reasons": reasons or [],
        "outcome": outcome,
        "error": err,
        "level": level,
    }


def junk(
    c, person: str, scope: str, *, account: str, message_id: str, origin: str = "chat", ports=None, **kw
) -> Result:
    """Move to Junk (Mail syncs it: Gmail Spam, iCloud Junk); tell + [Undo]."""
    why = off_reason()
    if why:
        return Result(False, why, {"error": "off"})
    if ports is None:
        return Result(False, "junk runs in the worker: run harbor-mail junk", {"needs": "worker"})
    found, _ = _find(ports, account, message_id)
    report = _new_report()
    row = _junk_row(ports, account, message_id, found)
    report["actions"].append(row)
    return _done(c, report, row, "Moved to Junk.", person, scope, {**kw, "origin": origin})


def unjunk(c, person: str, scope: str, *, account: str, message_id: str, ports=None, **kw) -> Result:
    why = off_reason()
    if why:
        return Result(False, why, {"error": "off"})
    if ports is None:
        return Result(False, "unjunk runs in the worker: run harbor-mail unjunk", {"needs": "worker"})
    code, data = _helper(ports, "unjunk", helper_input("unjunk", account=account, message_id=message_id))
    outcome, err = _helper_outcome(code, data)
    row = {
        "action": "unjunk",
        "account": account,
        "message_id": bare_id(message_id),
        "outcome": outcome,
        "error": err,
        "queued_id": kw.get("queued_id"),
    }
    report = _new_report()
    report["actions"].append(row)
    return _done(c, report, row, "Back in the Inbox.", person, scope, kw)


def _block_rows(ports, address: str, reason: str) -> tuple[dict, dict]:
    addr = norm_address(address)
    code, data = _helper(ports, "block", helper_input("block", address=addr))
    outcome, err = _helper_outcome(code, data)
    return (
        {"action": "block", "sender": addr, "sender_domain": _domain(addr), "outcome": outcome, "error": err},
        {"address": addr, "kind": "address", "reason": reason},
    )


def block(c, person: str, scope: str, *, address: str, origin: str = "chat", ports=None, **kw) -> Result:
    """Mail rule "Agent Harbor block: A" (From is A -> Junk, mark read) + a sender_block row
    honoured by triage before the model; tell + [Undo]."""
    why = off_reason()
    if why:
        return Result(False, why, {"error": "off"})
    addr = norm_address(address)
    if not _ADDR.match(addr):
        return Result(False, "that is not an email address", {"error": "bad_address"})
    if ports is None:
        return Result(False, "block runs in the worker: run harbor-mail block", {"needs": "worker"})
    report = _new_report()
    row, blk = _block_rows(ports, addr, str(kw.get("reason") or "blocked"))
    report["actions"].append(row)
    report["blocks"].append(blk)
    return _done(
        c, report, row, f"Blocked {addr}: their mail goes to Junk.", person, scope, {**kw, "origin": origin}
    )


def unblock(c, person: str, scope: str, *, address: str, ports=None, **kw) -> Result:
    why = off_reason()
    if why:
        return Result(False, why, {"error": "off"})
    addr = norm_address(address)
    if ports is None:
        return Result(False, "unblock runs in the worker: run harbor-mail unblock", {"needs": "worker"})
    code, data = _helper(ports, "unblock", helper_input("unblock", address=addr))
    outcome, err = _helper_outcome(code, data)
    row = {
        "action": "unblock",
        "sender": addr,
        "sender_domain": _domain(addr),
        "outcome": outcome,
        "error": err,
        "queued_id": kw.get("queued_id"),
    }
    report = _new_report()
    report["actions"].append(row)
    report["removed"].append(addr)
    return _done(c, report, row, f"Unblocked {addr}.", person, scope, kw)


def _done(c, report, row, ok_text, person, scope, kw) -> Result:
    outcome, err = row["outcome"], row.get("error")
    if outcome == "done":
        text = ok_text
    elif _needs_setup(outcome, err):
        text = (
            f"{ok_text.split(':')[0].rstrip('.')} needs harbor-mac 1.6 (the morning swap); "
            "recorded, it runs after the setup session"
        )
    else:
        text = f"{row['action']} failed: {err}"
    data = {"outcome": outcome, "needs_setup": _needs_setup(outcome, err), "action": row["action"]}
    if row["action"] == "block":
        data["blocked"] = True  # the sender_block row is in force whatever the helper said
    return _finish(
        c,
        report,
        outcome == "done" or row["action"] == "block",
        text,
        data,
        person=person,
        scope=scope,
        **_ctx_kw(kw),
    )


def unsubscribe(c, person: str, scope: str, *, account: str, message_id: str, ports=None, **kw) -> Result:
    """Only for a 'legitimate' verdict; the unsubscribe safety rule of item 2 is binding. A spam
    verdict gets junk + block and no request of any kind."""
    why = off_reason()
    if why:
        return Result(False, why, {"error": "off"})
    if ports is None:
        return Result(
            False, "unsubscribe runs in the worker: run harbor-mail unsubscribe", {"needs": "worker"}
        )
    mid = bare_id(message_id)
    found, err = _find(ports, account, mid)
    if found is None:
        return Result(False, f"could not read the message ({err})", {"error": err or "not_found"})
    v, reasons = _judge(ports, found)
    facts = found.get("facts") or {}
    if v == "legitimate" and not facts.get("list_unsubscribe_present"):
        # the browser fallback needs the page link from the HTML source (code, never rendered)
        again, _ = _find(ports, account, mid, want_html_link=True)
        found = again or found
    acct = found.get("account") or account
    base = {
        "account": acct,
        "message_id": mid,
        "sender": facts.get("sender"),
        "sender_domain": facts.get("sender_domain"),
        "verdict": v,
        "reasons": reasons,
    }
    report = _new_report()
    plan = unsubscribe_plan(found, v)
    attempt = {
        "message_id": mid,
        "sender_domain": facts.get("sender_domain"),
        "verdict": v,
        "method": plan["method"],
        "url_host": None,
        "status_code": None,
        "reason": plan["reason"],
    }
    data: dict = {"verdict": v, "reasons": reasons, "method": plan["method"]}
    if v == "spam":
        # junk + block only: never a request, never a link
        report["actions"].append({**base, "action": "unsubscribe", "outcome": "not_needed"})
        attempt["outcome"] = "skipped_spam"
        report["attempts"].append(attempt)
        report["actions"].append(_junk_row(ports, acct, mid, found, v, reasons))
        text = "Spam, not unsubscribed (never for spam): moved to Junk and the sender blocked."
        sender = facts.get("sender")
        if sender and known_sender(found, _contacts(ports, found)):
            # junk this message only; the address may be spoofed: blocking it needs his OK
            addr = norm_address(sender)
            report["actions"].append(
                {
                    "action": "block",
                    "sender": addr,
                    "sender_domain": _domain(addr),
                    "outcome": "refused",
                    "error": SPOOF_GUARD,
                    "level": "ask",
                }
            )
            data["block_needs_ok"] = addr
            text = (
                "Spam, not unsubscribed (never for spam): moved to Junk. I did not block "
                f"{addr}: it is a sender you know, so this one may be spoofed. Blocking it needs "
                "Owner's OK."
            )
        elif sender:
            row, blk = _block_rows(ports, sender, "spam verdict")
            report["actions"].append(row)
            report["blocks"].append(blk)
        data["needs_setup"] = any(_needs_setup(a["outcome"], a.get("error")) for a in report["actions"])
        return _finish(c, report, True, text, data, person=person, scope=scope, **_ctx_kw(kw))
    if plan["method"] == "one_click":
        url = plan["url"]
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        attempt["url_host"] = host if _HOST.match(host) else None
        try:
            status = int(ports.http.post(url))
        except ValueError as e:  # the client refused the URL before connecting
            attempt.update(outcome="refused", reason=str(e)[:200])
            report["actions"].append(
                {**base, "action": "unsubscribe", "outcome": "refused", "error": str(e)[:200]}
            )
            report["attempts"].append(attempt)
            return _finish(
                c, report, False, f"Not unsubscribed: {e}", data, person=person, scope=scope, **_ctx_kw(kw)
            )
        except OSError as e:
            attempt.update(outcome="failed", reason=type(e).__name__)
            report["actions"].append(
                {**base, "action": "unsubscribe", "outcome": "failed", "error": type(e).__name__}
            )
            report["attempts"].append(attempt)
            return _finish(
                c,
                report,
                False,
                f"The unsubscribe request failed ({type(e).__name__}).",
                data,
                person=person,
                scope=scope,
                **_ctx_kw(kw),
            )
        attempt["status_code"] = status
        ok = 200 <= status < 300
        attempt["outcome"] = "sent" if ok else "failed"
        report["actions"].append(
            {
                **base,
                "action": "unsubscribe",
                "outcome": "done" if ok else "failed",
                "error": None if ok else f"HTTP {status}",
            }
        )
        report["attempts"].append(attempt)
        data["status_code"] = status
        if ok:
            report["actions"].append(_junk_row(ports, acct, mid, found, v, reasons))
            data["needs_setup"] = any(_needs_setup(a["outcome"], a.get("error")) for a in report["actions"])
        text = (
            f"Unsubscribed from {facts.get('sender_domain')} (one-click, HTTP {status});"
            " the email goes to Junk."
            if ok
            else f"The one-click unsubscribe answered HTTP {status}; not confirmed."
        )
        return _finish(c, report, ok, text, data, person=person, scope=scope, **_ctx_kw(kw))
    if plan["method"] == "mailto":
        mail = plan["mail"]
        card = ports.card(mail)
        attempt.update(outcome="approval_pending", url_host=None)
        report["actions"].append({**base, "action": "unsubscribe", "outcome": "pending"})
        report["attempts"].append(attempt)
        data.update(mail=mail, approval=card)
        text = (
            "Unsubscribing needs an email to the list: ask Owner to approve this exact message "
            "(ask_owner kind approval with this mail), then send it with harbor-mail send."
        )
        return _finish(c, report, True, text, data, person=person, scope=scope, **_ctx_kw(kw))
    if plan["method"] == "browser" and plan.get("url"):
        host = (urllib.parse.urlsplit(plan["url"]).hostname or "").lower()
        attempt["url_host"] = host if _HOST.match(host) else None
        res = ports.browser_open(person, scope, plan["url"], throwaway=True)
        if not getattr(res, "available", False):
            attempt.update(outcome="needs_browser", reason=NO_HEADER_LINE)
            report["actions"].append(
                {**base, "action": "unsubscribe", "outcome": "pending", "error": "needs_browser"}
            )
            report["attempts"].append(attempt)
            return _finish(
                c,
                report,
                False,
                NO_HEADER_LINE,
                {**data, "needs_browser": True},
                person=person,
                scope=scope,
                **_ctx_kw(kw),
            )
        attempt["outcome"] = "sent" if res.ok else "failed"
        report["actions"].append({**base, "action": "unsubscribe", "outcome": "done" if res.ok else "failed"})
        report["attempts"].append(attempt)
        return _finish(
            c,
            report,
            res.ok,
            res.text,
            {**data, "browser": res.data},
            person=person,
            scope=scope,
            **_ctx_kw(kw),
        )
    # no usable way: tell him, do nothing
    outcome = plan.get("outcome") or "refused"
    attempt["outcome"] = outcome if outcome != "no_header" else "no_header"
    report["actions"].append(
        {
            **base,
            "action": "unsubscribe",
            "outcome": "pending" if outcome == "no_header" else "refused",
            "error": plan["reason"][:200],
        }
    )
    report["attempts"].append(attempt)
    return _finish(
        c,
        report,
        False,
        plan["reason"],
        {**data, "needs_browser": outcome == "no_header"},
        person=person,
        scope=scope,
        **_ctx_kw(kw),
    )


def check_approval(
    c, approval: str, account: str, message_id: str, owner_user_id: int | None = None
) -> str | None:
    """None when `approval` is an approved, unexpired, unused mail.delete approval of exactly this
    message, answered by the scope's owner; else why not."""
    if not approval or not _APPROVAL.match(approval):
        return "no approval"
    row = c.execute(
        "SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval"
        " WHERE approval_id=?",
        (approval,),
    ).fetchone()
    if row is None:
        return "unknown approval"
    if row[0] != DELETE_ACTION:
        return "the approval is not for deleting mail"
    if row[1] != delete_hash(account, message_id):
        return "the approval is for another message"
    if row[2] != "approved":
        return f"the approval is {row[2]}"
    if row[4] is not None:
        return "the approval was already used"
    if int(row[3] or 0) <= int(datetime.now(UTC).timestamp()):
        return "the approval expired"
    if owner_user_id is None:
        from agent_harbor.config import AUTHORIZED_USER_ID

        owner_user_id = int(AUTHORIZED_USER_ID)
    if approval.startswith("ask-"):
        ask = c.execute("SELECT answered_by FROM ask_request WHERE ask_id=?", (int(approval[4:]),)).fetchone()
    else:
        ask = c.execute(
            "SELECT a.answered_by FROM engine_approval e JOIN ask_request a ON a.ask_id = e.ask_id"
            " WHERE e.approval_id=?",
            (approval,),
        ).fetchone()
    if ask is None or ask[0] != f"telegram:{owner_user_id}":
        return "the approval was not given by the owner"
    return None


def delete(
    c, person: str, scope: str, *, account: str, message_id: str, approval: str | None, ports=None, **kw
) -> Result:
    """Move to Trash. ALWAYS an approval card first (autonomy.mail_delete is fixed `ask`); no
    approval: refused, nothing called. With a database the approval is checked here too (the
    helper checks it again and burns it)."""
    why = off_reason()
    if why:
        return Result(False, why, {"error": "off"})
    mid = bare_id(message_id)
    if not approval or not _APPROVAL.match(str(approval)):
        return Result(
            False,
            "deleting an email always needs Owner's approval first; nothing done",
            {"error": "needs_approval", "payload_hash": delete_hash(account, mid)},
        )
    if isinstance(c, sqlite3.Connection):
        bad = check_approval(c, approval, account, mid, kw.get("owner_user_id"))
        if bad:
            return Result(False, f"Not deleted: {bad}.", {"error": "refused"})
    if ports is None:
        return Result(False, "delete runs in the worker: run harbor-mail delete", {"needs": "worker"})
    params = helper_input("delete", account=account, message_id=mid)
    code, data = _helper(ports, "delete", params, approval=approval)
    outcome, err = _helper_outcome(code, data)
    row = {
        "action": "delete",
        "account": account,
        "message_id": mid,
        "approval_id": approval,
        "outcome": outcome,
        "error": err,
        "level": "ask",
        "queued_id": kw.get("queued_id"),
    }
    report = _new_report()
    report["actions"].append(row)
    return _done(c, report, row, "Moved to Trash.", person, scope, kw)


# ---- engine ops (coordinator: EngineDesk.call) ---------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


_Reason = Field(default_factory=list, max_length=MAX_REASONS)


class ActionRow(_Args):
    action: Literal["auth", "junk", "unjunk", "block", "unblock", "unsubscribe", "delete"]
    account: str = Field(default="", max_length=200)
    message_id: str | None = Field(default=None, max_length=998)
    sender: str | None = Field(default=None, max_length=254)
    sender_domain: str | None = Field(default=None, max_length=253)
    verdict: Literal["legitimate", "spam"] | None = None
    reasons: list[str] = _Reason
    outcome: Literal["pending", "done", "refused", "failed", "helper_too_old", "not_needed"]
    error: str | None = Field(default=None, max_length=200)
    level: Literal["silent", "tell", "ask"] | None = None
    approval_id: str | None = Field(default=None, max_length=64)
    queued_id: int | None = Field(default=None, ge=1)


class AttemptRow(_Args):
    message_id: str = Field(max_length=998)
    sender_domain: str | None = Field(default=None, max_length=253)
    verdict: Literal["legitimate", "spam"]
    method: Literal["one_click", "mailto", "browser", "none"]
    url_host: str | None = Field(default=None, max_length=253, pattern=r"^[a-z0-9.-]+$")
    status_code: int | None = Field(default=None, ge=100, le=599)
    outcome: Literal[
        "sent", "approval_pending", "refused", "failed", "no_header", "needs_browser", "skipped_spam"
    ]
    reason: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _safe(self):
        # the safety rule, checked again on the coordinator: no request was ever made for spam
        if self.verdict == "spam" and (self.method != "none" or self.status_code is not None):
            raise ValueError("a spam verdict never unsubscribes")
        return self


class BlockRow(_Args):
    address: str = Field(max_length=254)
    kind: Literal["address"] = "address"
    reason: str = Field(default="", max_length=200)


class Report(_Args):
    actions: list[ActionRow] = Field(default_factory=list, max_length=6)
    attempts: list[AttemptRow] = Field(default_factory=list, max_length=2)
    blocks: list[BlockRow] = Field(default_factory=list, max_length=2)
    removed: list[str] = Field(default_factory=list, max_length=2)


class MessageArgs(_Args):
    message_id: str = Field(min_length=1, max_length=998, description="The Message-ID (no angle brackets).")
    account: str = Field(
        default="", max_length=200, description="The Mail account (from harbor-mail recent)."
    )
    report: Report | None = Field(default=None, description="Filled by harbor-mail only.")


class AddressArgs(_Args):
    address: str = Field(min_length=3, max_length=254)
    report: Report | None = None


class AuthArgs(_Args):
    message_id: str = Field(min_length=1, max_length=998)


class BlockListArgs(_Args):
    queued: bool = Field(default=False, description="List the helper work waiting for the worker instead.")


ARGS: dict = {
    "mail_auth": AuthArgs,
    "mail_block_list": BlockListArgs,
    "mail_junk": MessageArgs,
    "mail_unjunk": MessageArgs,
    "mail_block": AddressArgs,
    "mail_unblock": AddressArgs,
    "mail_unsubscribe": MessageArgs,
    "mail_delete": MessageArgs,
}


def _refused(text: str):
    from agent_harbor.engine.act import Refused

    return Refused(text)


def _person(c, scope: str) -> str | None:
    from agent_harbor import profile as PF

    return PF.person_of_scope(c, scope)


def _level(c, person: str, scope: str, key: str) -> str:
    from agent_harbor.awareness import settings as S

    try:
        v = S.effective(c, person, scope, key)
    except (KeyError, sqlite3.Error):
        return "tell"
    return v if v in ("silent", "tell") else "tell"


def engine_op(desk, ctx, op: str, a):
    """mail_* engine ops (reads -> (text, data); changes -> a plan for EngineDesk._perform)."""
    db = desk.db
    person = _person(db.conn, ctx.scope) or ctx.owner
    if op == "mail_block_list":
        return _read_list(db, person, ctx.scope, a.queued)
    if op == "mail_auth":
        return _read_auth(db, person, ctx.scope, a.message_id)
    why = off_reason()
    if why and op != "mail_unblock":  # lifting a block is the safe direction: allowed while off
        raise _refused(why)
    if op == "mail_delete":
        return _plan_delete(desk, ctx, person, a)
    if op in ("mail_junk", "mail_unjunk", "mail_unsubscribe"):
        return _plan_message(desk, ctx, person, op, a)
    if op in ("mail_block", "mail_unblock"):
        return _plan_address(desk, ctx, person, op, a)
    raise _refused(f"{op} is not a mail operation")


def _read_list(db, person: str, scope: str, queued: bool):
    if queued:
        rows = db.query(
            "SELECT action_id, action, account, message_id, sender, approval_id FROM mail_action"
            " WHERE person=? AND scope=? AND outcome='queued' ORDER BY action_id LIMIT 50",
            (person, scope),
        )
        items = [dict(r) for r in rows]
        return (
            f"{len(items)} mail action(s) waiting for the worker." if items else "Nothing waiting.",
            {"queued": items},
        )
    rows = db.query(
        "SELECT block_id, address, kind, created_at FROM sender_block WHERE person=? AND scope=?"
        " AND status='active' ORDER BY block_id LIMIT 200",
        (person, scope),
    )
    items = [dict(r) for r in rows]
    if not items:
        return "No blocked senders.", {"blocks": []}
    return "Blocked: " + ", ".join(i["address"] for i in items), {"blocks": items}


def _read_auth(db, person: str, scope: str, message_id: str):
    r = db.one(
        "SELECT verdict, reasons, sender, sender_domain, created_at FROM mail_action WHERE person=? AND"
        " scope=? AND message_id=? AND verdict IS NOT NULL ORDER BY action_id DESC LIMIT 1",
        (person, scope, bare_id(message_id)),
    )
    if r is None:
        return "No verdict recorded yet: run harbor-mail auth --message-id <id> (it reads the headers).", {}
    reasons = json.loads(r["reasons"] or "[]")
    return f"{r['verdict']}: " + "; ".join(reasons), {
        "verdict": r["verdict"],
        "reasons": reasons,
        "sender": r["sender"],
        "sender_domain": r["sender_domain"],
    }


def _origin(ctx) -> str:
    o = str(ctx.origin or "chat")
    if o in ("command", "undo", "chat"):
        return o
    if o.startswith("job:"):
        return "triage"
    return "act" if o in ("words", "handoff") else "chat"


def _check_report(op: str, rep: Report, mid: str | None = None) -> dict:
    want = {
        "mail_junk": "junk",
        "mail_unjunk": "unjunk",
        "mail_unsubscribe": "unsubscribe",
        "mail_delete": "delete",
        "mail_block": "block",
        "mail_unblock": "unblock",
    }[op]
    if not rep.actions or rep.actions[0].action != want:
        raise _refused(f"the report is not a {want}")
    if mid is not None and any(r.message_id not in (None, mid) for r in rep.actions):
        raise _refused("the report is about another message")
    if op != "mail_unsubscribe" and rep.attempts:
        raise _refused("unsubscribe attempts belong to mail_unsubscribe")
    if op not in ("mail_block", "mail_unsubscribe") and rep.blocks:
        raise _refused("blocks belong to mail_block or mail_unsubscribe")
    if op != "mail_unblock" and rep.removed:
        raise _refused("removing a block belongs to mail_unblock")
    for r in rep.actions:
        if r.action == "unsubscribe" and r.verdict == "spam" and r.outcome == "done":
            raise _refused("a spam verdict never unsubscribes")
    return rep.model_dump()


def _undo_spec(report: dict, ids: dict) -> dict | None:
    for a in report["actions"]:
        if a["action"] == "junk" and a["outcome"] == "done":
            return {
                "op": "mail_unjunk",
                "args": {"message_id": a["message_id"], "account": a.get("account") or ""},
            }
        if a["action"] == "block" and report.get("blocks"):
            return {"op": "mail_unblock", "args": {"address": report["blocks"][0]["address"]}}
    return None


def _plan_message(desk, ctx, person: str, op: str, a: MessageArgs) -> dict:
    db = desk.db
    mid = bare_id(a.message_id)
    payload = {"message_id": mid, "account": a.account}
    level = _level(db.conn, person, ctx.scope, "autonomy.mail_junk")
    if a.report is not None:
        report = _check_report(op, a.report, mid)
    elif op == "mail_unsubscribe":
        raise _refused("unsubscribe needs the headers: run harbor-mail unsubscribe --message-id <id>")
    else:
        # no worker report (triage executor, [Undo], a model call): queue the helper work
        report = _new_report()
        report["actions"].append(
            {"action": op[5:], "account": a.account, "message_id": mid, "outcome": "pending", "level": level}
        )

    def run():
        with db.tx() as c:
            rep = report
            queue = a.report is None
            if queue:
                rep = {**report, "actions": [{**report["actions"][0], "outcome": "pending"}]}
            ids = write_report(
                c,
                rep,
                person=person,
                scope=ctx.scope,
                caller=ctx.caller,
                owner=ctx.owner,
                origin=_origin(ctx),
                task_id=ctx.task_id,
            )
            if queue:
                c.execute("UPDATE mail_action SET outcome='queued' WHERE action_id=?", (ids["actions"][0],))
            if op == "mail_unjunk" and ctx.origin == "undo":
                c.execute(
                    "UPDATE mail_action SET undo_state='undone' WHERE person=? AND scope=? AND message_id=?"
                    " AND action='junk' AND undo_state='available'",
                    (person, ctx.scope, mid),
                )
        undo = None if queue else _undo_spec(rep, ids)
        first = rep["actions"][0]
        if queue:
            text = {"mail_junk": "Moving it to Junk", "mail_unjunk": "Moving it back to the Inbox"}[
                op
            ] + " (queued for the Mac mini's mail helper)."
            undo = {"op": "mail_unjunk", "args": payload} if op == "mail_junk" else None
        else:
            text = _report_text(rep)
        return (
            text,
            {"mail_action_ids": ids["actions"], "outcome": first["outcome"]},
            undo,
            f"mail:{mid[:80]}",
        )

    decision = level if op == "mail_junk" else "tell"
    return {
        "payload": payload,
        "decision": decision if ctx.origin not in ("command", "undo") else "tell",
        "run": run,
    }


def _report_text(rep: dict) -> str:
    parts = []
    for r in rep["actions"]:
        what = {
            "junk": "moved to Junk",
            "unjunk": "back in the Inbox",
            "block": f"blocked {r.get('sender')}",
            "unblock": f"unblocked {r.get('sender')}",
            "unsubscribe": "unsubscribed",
            "delete": "moved to Trash",
            "auth": "checked",
        }[r["action"]]
        if r["outcome"] == "done":
            parts.append(what.capitalize())
        elif r["outcome"] == "helper_too_old":
            parts.append(f"{what} after the helper update (harbor-mac 1.6)")
        elif r["outcome"] in ("not_needed", "pending"):
            continue
        else:
            parts.append(f"{what}: {r['outcome']}")
    return ("; ".join(parts) or "Recorded") + "."


def _plan_address(desk, ctx, person: str, op: str, a: AddressArgs) -> dict:
    db = desk.db
    addr = norm_address(a.address)
    if not _ADDR.match(addr):
        raise _refused("that is not an email address")
    payload = {"address": addr}
    level = _level(db.conn, person, ctx.scope, "autonomy.mail_block")
    grant = None
    if op == "mail_block" and spoof_guarded(db.conn, person, ctx.scope, addr):
        # review r1 should-fix 6: a spam verdict for a known sender held its block; any block of
        # that address now needs his OK (an Ask approval of exactly {address})
        grant = desk._approve_or_raise(
            ctx,
            "mail_block",
            payload,
            [f"{addr} is a sender you know and a message from it failed the checks, so it may be spoofed"],
            f"block {addr} (their mail would go to Junk)",
        )
    if a.report is not None:
        report = _check_report(op, a.report)
        if any(norm_address(b["address"]) != addr for b in report["blocks"]) or any(
            norm_address(x) != addr for x in report["removed"]
        ):
            raise _refused("the report is about another address")
        queue = False
    else:
        report = _new_report()
        report["actions"].append(
            {
                "action": op[5:],
                "sender": addr,
                "sender_domain": _domain(addr),
                "outcome": "pending",
                "level": level,
            }
        )
        if op == "mail_block":
            report["blocks"].append({"address": addr, "kind": "address", "reason": "blocked"})
        else:
            report["removed"].append(addr)
        queue = True

    def run():
        with db.tx() as c:
            ids = write_report(
                c,
                report,
                person=person,
                scope=ctx.scope,
                caller=ctx.caller,
                owner=ctx.owner,
                origin=_origin(ctx),
                task_id=ctx.task_id,
            )
            if queue:
                c.execute("UPDATE mail_action SET outcome='queued' WHERE action_id=?", (ids["actions"][0],))
            if op == "mail_unblock":
                c.execute(
                    "UPDATE mail_action SET undo_state='undone' WHERE person=? AND scope=? AND sender=?"
                    " AND action='block' AND undo_state='available'",
                    (person, ctx.scope, addr),
                )
        undo = {"op": "mail_unblock", "args": {"address": addr}} if op == "mail_block" else None
        if queue:
            text = (
                f"Blocked {addr}: triage skips their mail now; the Mail rule is queued for the mail helper."
                if op == "mail_block"
                else f"Unblocked {addr}; the Mail rule removal is queued."
            )
        else:
            text = _report_text(report)
        return text, {"mail_action_ids": ids["actions"], "blocks": ids["blocks"]}, undo, f"sender:{addr}"

    decision = level if op == "mail_block" else "tell"
    plan = {
        "payload": payload,
        "decision": decision if ctx.origin not in ("command", "undo") else "tell",
        "run": run,
    }
    if grant is not None:
        plan["grant"] = grant
    return plan


def _describe_message(db, scope: str, mid: str) -> str:
    """From, Subject and date of the message to delete, for his approval card (review r1
    should-fix 7), from the triage record (mail_item). Shown as data, one line, capped."""

    def one_line(v, n: int) -> str:
        return "".join(ch for ch in " ".join(str(v or "").split()) if ch.isprintable())[:n]

    try:
        row = db.one(
            "SELECT sender_name, sender_address, subject, date_received FROM mail_item"
            " WHERE scope=? AND message_id IN (?, ?) ORDER BY item_id DESC LIMIT 1",
            (scope, mid, f"<{mid}>"),
        )
    except sqlite3.Error:
        row = None
    if row is None:
        return f"Message-ID {one_line(mid, 120)}, not one I have triaged, so From and Subject are unknown"
    who = one_line(row["sender_name"], 60)
    addr = one_line(row["sender_address"], 120)
    sender = f"{who} <{addr}>" if who and addr else (addr or who or "unknown sender")
    when = ""
    if row["date_received"]:
        when = datetime.fromtimestamp(int(row["date_received"]), UTC).strftime("%Y-%m-%d %H:%M UTC")
    subject = one_line(row["subject"], 100) or "(no subject)"
    return f'From {sender}, Subject "{subject}"' + (f", {when}" if when else "")


def spoof_guarded(c, person: str, scope: str, address: str) -> bool:
    """A held block (SPOOF_GUARD) for this address, and no block in force since."""
    addr = norm_address(address)
    held = c.execute(
        "SELECT 1 FROM mail_action WHERE person=? AND scope=? AND sender=? AND action='block'"
        " AND outcome='refused' AND error=? LIMIT 1",
        (person, scope, addr, SPOOF_GUARD),
    ).fetchone()
    return held is not None and not is_blocked(c, person, scope, addr)


def _plan_delete(desk, ctx, person: str, a: MessageArgs) -> dict:
    """Always an approval of exactly {message_id, account}; once approved, the engine approval row
    the helper checks (action mail.delete, payload hash delete_hash) and a queued delete."""
    db = desk.db
    mid = bare_id(a.message_id)
    payload = {"message_id": mid, "account": a.account}
    if a.report is not None:
        report = _check_report("mail_delete", a.report, mid)
        row = report["actions"][0]
        q = db.one(
            "SELECT * FROM mail_action WHERE action_id=? AND person=? AND scope=? AND action='delete'"
            " AND outcome='queued' AND message_id=?",
            (int(row.get("queued_id") or 0), person, ctx.scope, mid),
        )
        if q is None or q["approval_id"] != row.get("approval_id"):
            raise _refused("no approved delete is waiting for this message")

        def run_report():
            with db.tx() as c:
                ids = write_report(
                    c,
                    report,
                    person=person,
                    scope=ctx.scope,
                    caller=ctx.caller,
                    owner=ctx.owner,
                    origin=_origin(ctx),
                    task_id=ctx.task_id,
                )
            return _report_text(report), {"mail_action_ids": ids["actions"]}, None, f"mail:{mid[:80]}"

        return {
            "payload": {**payload, "report_for": q["action_id"]},
            "decision": "tell",
            "run": run_report,
            "key": hashlib.sha256(f"mail_delete_report:{q['action_id']}".encode()).hexdigest(),
        }
    grant = desk._approve_or_raise(
        ctx,
        "mail_delete",
        payload,
        ["deleting an email always needs your OK (autonomy.mail_delete is ask)"],
        f"move an email to Trash ({_describe_message(db, ctx.scope, mid)}; account {a.account or 'default'})",
    )

    def run():
        import secrets

        approval_id = secrets.token_hex(16)
        with db.tx() as c:
            ask = c.execute(
                "SELECT ask_id, expires_at, answered_at FROM ask_request WHERE ask_id=?", (grant,)
            ).fetchone()
            act_row = c.execute(
                "SELECT action_id FROM engine_action WHERE idempotency_key=?",
                (hashlib.sha256(f"grant:{grant}".encode()).hexdigest(),),
            ).fetchone()
            base = ask["answered_at"] or ask["expires_at"]
            exp = int(datetime.fromisoformat(base.replace("Z", "+00:00")).timestamp()) + 2700
            c.execute(
                "INSERT INTO engine_approval (approval_id, caller, scope, owner, action, payload_hash,"
                " action_id, task_id, ask_id, expires_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    approval_id,
                    ctx.caller,
                    ctx.scope,
                    ctx.owner,
                    DELETE_ACTION,
                    delete_hash(a.account, mid),
                    act_row[0],
                    ctx.task_id,
                    grant,
                    exp,
                    _now_iso(),
                ),
            )
            rep = _new_report()
            rep["actions"].append(
                {
                    "action": "delete",
                    "account": a.account,
                    "message_id": mid,
                    "approval_id": approval_id,
                    "outcome": "pending",
                    "level": "ask",
                }
            )
            ids = write_report(
                c,
                rep,
                person=person,
                scope=ctx.scope,
                caller=ctx.caller,
                owner=ctx.owner,
                origin=_origin(ctx),
                task_id=ctx.task_id,
            )
            c.execute("UPDATE mail_action SET outcome='queued' WHERE action_id=?", (ids["actions"][0],))
        text = "Approved: moving it to Trash (the mail helper does it once)."
        return text, {"approval_id": approval_id, "queued_id": ids["actions"][0]}, None, f"mail:{mid[:80]}"

    if grant is None:  # cannot happen (_approve_or_raise raises); fail closed anyway
        raise _refused("deleting an email needs Owner's approval")
    return {"payload": payload, "decision": "tell", "run": run, "grant": grant}


# ---- preview (worker side) -----------------------------------------------------------------------


def preview_run(cfg, eng: dict, tick=lambda: True) -> dict:
    """`mail_auth --message-id <id>`: the verdict and its reasons, no action, no model. Runs only
    in the worker (worker/preview_runner.py); the worker module is loaded by name so the
    coordinator never imports the store reader."""
    worker = importlib.import_module("agent_harbor.worker.mail_actions_worker")
    return worker.preview_run(cfg, eng, tick)


# ---- the queue drain in the regular mail run (integration 0117 fix f) -----------------------------
#
# Queued helper work ([Undo], triage executor, model calls without a worker report) used to run
# only when `harbor-mail` was called in a session. The mail watch lease now carries the queue
# (lease_queue, coordinator, switch `mail_actions` on), the worker's watch step runs it before the
# probe (run_queued: at most DRAIN_MAX items, DRAIN_BUDGET_S overall, each helper call keeps its
# own timeout), and the completion writes the reports onto their queued rows (apply_drained, plain
# code, every row must be one of this person's queued rows). A helper that is too old, missing or
# not authorized is needs_setup: the drain stops, the rows stay queued, nothing is written and no
# error is posted; they run after the setup session.

DRAIN_MAX = 5
DRAIN_BUDGET_S = 60.0
_DRAIN_OPS = ("junk", "unjunk", "block", "unblock", "delete")


def lease_queue(c, person: str | None, scope: str) -> dict:
    """The lease key for the worker's mail watch step ({} when off or nothing is queued)."""
    try:
        if not person or off_reason():
            return {}
        rows = c.execute(
            "SELECT action_id, action, account, message_id, sender, approval_id FROM mail_action"
            " WHERE person=? AND scope=? AND outcome='queued' ORDER BY action_id LIMIT ?",
            (person, scope, DRAIN_MAX),
        ).fetchall()
    except sqlite3.Error:
        return {}
    items = [dict(r) for r in rows if r["action"] in _DRAIN_OPS]
    return {"mail_actions": {"person": person, "scope": scope, "queued": items}} if items else {}


def run_one(ports, person: str, scope: str, q: dict) -> tuple[str, dict, Result] | None:
    """One queued row through its action (worker side): (op, engine-op args, result) or None."""
    act, qid = q.get("action"), int(q.get("action_id") or 0)
    kw = {"ports": ports, "queued_id": qid}
    if act in ("junk", "unjunk"):
        fn = junk if act == "junk" else unjunk
        acct, mid = q.get("account") or "", q.get("message_id") or ""
        res = fn(None, person, scope, account=acct, message_id=mid, **kw)
        if act == "junk":  # a queued junk reports onto its queued row
            for a in res.data.get("report", {}).get("actions", []):
                a["queued_id"] = qid
        args = {"message_id": q.get("message_id") or "", "account": q.get("account") or ""}
    elif act in ("block", "unblock"):
        fn = block if act == "block" else unblock
        res = fn(None, person, scope, address=q.get("sender") or "", **kw)
        for a in res.data.get("report", {}).get("actions", []):
            a["queued_id"] = qid
        res.data.get("report", {})["blocks"] = []  # the block row exists already
        args = {"address": q.get("sender") or ""}
    elif act == "delete":
        res = delete(
            None,
            person,
            scope,
            account=q.get("account") or "",
            message_id=q.get("message_id") or "",
            approval=q.get("approval_id"),
            **kw,
        )
        args = {"message_id": q.get("message_id") or "", "account": q.get("account") or ""}
    else:
        return None
    return "mail_" + act, args, res


def run_queued(
    ports, person: str, scope: str, queued, *, budget_s: float = DRAIN_BUDGET_S, clock=None
) -> dict:
    """Worker: run the leased queue. {"done": [{queued_id, op, report}], "needs_setup": bool,
    "left": n}. Never raises; stops at the budget or at the first needs_setup answer."""
    import time

    clock = clock or time.monotonic
    out: dict = {"done": [], "needs_setup": False, "left": 0}
    items = [q for q in (queued or []) if isinstance(q, dict)][:DRAIN_MAX]
    if off_reason():
        out["left"] = len(items)
        return out
    start = clock()
    for i, q in enumerate(items):
        if clock() - start > budget_s:
            out["left"] = len(items) - i
            break
        try:
            got = run_one(ports, person, scope, q)
        except Exception as e:  # noqa: BLE001 - one bad row never stops the mail run
            log.warning("queued mail action %s: %s", q.get("action_id"), type(e).__name__)
            continue
        if got is None:
            continue
        op, _args, res = got
        if res.data.get("needs_setup"):
            out["needs_setup"] = True
            out["left"] = len(items) - i
            break
        rep = res.data.get("report")
        if rep:
            out["done"].append({"queued_id": int(q.get("action_id") or 0), "op": op, "report": rep})
    return out


def apply_drained(c, *, person: str | None, scope: str, caller: str, owner: str, drained) -> int:
    """Coordinator (inside the mail watch completion): write the worker's reports onto their
    queued rows. Each report is validated as a worker report and may only touch queued rows of
    this person and scope (write_report refuses anything else). Returns the rows written."""
    if not person or not isinstance(drained, dict):
        return 0
    n = 0
    for item in (drained.get("done") or [])[:DRAIN_MAX]:
        try:
            op = str(item.get("op") or "")
            if op[5:] not in _DRAIN_OPS:
                continue
            rep = _check_report(op, Report.model_validate(item.get("report") or {}))
            if not rep["actions"] or any(not a.get("queued_id") for a in rep["actions"]):
                continue  # only the queued rows; nothing new is created from the mail run
            c.execute("SAVEPOINT mail_drain")
            try:
                write_report(c, rep, person=person, scope=scope, caller=caller, owner=owner, origin="triage")
                c.execute("RELEASE mail_drain")
                n += 1
            except (ValueError, sqlite3.Error) as e:
                c.execute("ROLLBACK TO mail_drain")
                c.execute("RELEASE mail_drain")
                log.warning("mail drain report refused: %s", e)
        except Exception as e:  # noqa: BLE001 - a bad report is skipped, the mail run still records
            log.warning("mail drain report skipped: %s", type(e).__name__)
    return n
