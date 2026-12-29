"""The mail probe: the cheap, deterministic part of a mail watcher (the design notes,
2.3, 2.5, 6.2). Runs on the mini worker only (its pinned Python has Full Disk Access); never in the
coordinator. No model.

One probe call:
1. Reads new messages above the cursor through `connectors.mail_store.scan` (child process, 20 s
   timeout, read-only), only in the allowlisted accounts and only INBOX and Shelly. The allowlist
   is the intersection of the job's accounts and the file written in the setup session
   (`~/agent-harbor/config/mail-allowlist.json`), so a job can never widen it.
2. Dedupes on Message-ID against what the coordinator already saw (the lease carries them).
3. Applies the deterministic filters (PA 2.5): ignored senders and domains, no-reply style senders
   in INBOX. Mail in the Shelly mailbox is never filtered (the owner handed it over). Only a verified
   hand-off counts as Shelly mail: sent from one of the owner's own addresses (`owner_addresses` in
   the allowlist file, default `mail_store.OWNER_ADDRESSES`) or labelled after it was first seen
   without the label (mail_store.verify_handoff); any other Shelly-labelled mail is INBOX mail.
4. Holds back partly downloaded messages for up to an hour (the cursor stays before them, so the
   next probe reads them again), then reads the body through `harbor-mac mail body`.
5. First run (no cursor): a baseline. Everything already in the store is recorded as seen and
   nothing is triaged, so turning the watcher on does not triage a week of old mail. Set
   `"backfill": true` in the job config to triage the last 7 days instead.

What leaves this module: headers, the body text for triage (in memory only, never reported to the
coordinator: decision 13), attachment names and sizes.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.connectors import mail_store as MS

log = logging.getLogger("agent_harbor.engine.probe_mail")

BATCH = 20  # = triage.MAX_ITEMS: one probe hands at most one triage session's worth
BASELINE_MAX_SCANS = 25  # x 200 per scan: up to 5000 messages in the 7-day window
NOREPLY_RE = re.compile(
    r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|noreply|notifications?|newsletters?|news|marketing|"
    r"mailer-daemon|bounces?)(?:[+-][^@]*)?@",
    re.I,
)
ALLOWLIST_FILE = "mail-allowlist.json"


class ProbeConfigError(RuntimeError):
    """The watcher cannot run as configured (no allowlist, account not on it): fail closed."""


def read_owner_addresses(path: Path) -> list[str]:
    """The owner's own addresses from the allowlist file (`owner_addresses`), else the defaults.
    A present but empty or malformed list falls back to the defaults too (never "nobody")."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        data = None
    got = data.get("owner_addresses") if isinstance(data, dict) else None
    if isinstance(got, list):
        addrs = [a.strip() for a in got if isinstance(a, str) and "@" in a and a.strip()]
        if addrs:
            return addrs
    return list(MS.OWNER_ADDRESSES)


def read_allowlist(path: Path) -> tuple[bool, set[str]]:
    """(enabled, accounts) from the setup-session file. Missing or unreadable = (False, {})."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return False, set()
    if not isinstance(data, dict):
        return False, set()
    accts = data.get("accounts")
    accounts = (
        {a.strip() for a in accts if isinstance(a, str) and a.strip()} if isinstance(accts, list) else set()
    )
    return bool(data.get("enabled")) and bool(accounts), accounts


@dataclass
class ProbedMessage:
    m: MS.MailMessage
    state: str  # new | filtered | baseline | no_body
    reason: str = ""

    def meta(self) -> dict:
        """What is reported to the coordinator: never the body (decision 13)."""
        m = self.m
        return {
            "message_id": m.message_id,
            # every key the coordinator marks seen (Shelly hand-offs: also shelly:<id>, task 0060)
            "seen_keys": MS.seen_keys(m),
            "account": m.account,
            "mailbox": m.mailbox,
            "rowid": m.rowid,
            "sender_address": m.sender_address[:254],
            "sender_name": m.sender_name[:200],
            "subject": m.subject[:300],
            "date_received": m.date_received,
            "attachments": [
                {k: a.get(k) for k in ("name", "content_type", "size")} for a in (m.attachments or [])[:20]
            ],
            "state": self.state,
            "reason": self.reason[:200],
        }


@dataclass
class ProbeResult:
    messages: list[ProbedMessage]
    cursor: MS.MailCursor
    baseline: bool
    has_more: bool
    freshness: str  # fresh | night | launched | waiting | incident | unknown
    held: int = 0  # partial messages held back for a later probe
    notes: list[str] = field(default_factory=list)

    def to_triage(self) -> list[ProbedMessage]:
        return [p for p in self.messages if p.state in ("new", "no_body")]


class ProbeState:
    """Small worker-local state between runs (internal disk): first-seen times of partial messages
    and the Mail-launch time of the freshness check."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("partial", {})
        self.data.setdefault("launched_at", None)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, sort_keys=True))
        tmp.replace(self.path)


def filter_reason(m: MS.MailMessage, cfg: dict) -> str | None:
    """Deterministic filters (PA 2.5). None = keep for triage."""
    if MS.is_shelly(m):
        return None  # a hand-off from the owner is never filtered
    addr = (m.sender_address or "").strip().lower()
    dom = addr.rsplit("@", 1)[-1] if "@" in addr else ""
    if addr in {s.strip().lower() for s in cfg.get("ignore_senders", []) if isinstance(s, str)}:
        return "ignored sender"
    for d in cfg.get("ignore_domains", []):
        if (
            isinstance(d, str)
            and d.strip()
            and (dom == d.strip().lower() or dom.endswith("." + d.strip().lower()))
        ):
            return "ignored domain"
    if cfg.get("drop_noreply", True) and NOREPLY_RE.match(addr):
        return "no-reply sender"
    # W22: the owner's `ignore` rules (engine domain, PA 4.4): every key a rule gives must hold
    # (same test as engine.rules.mail_matches); the reason names the rule so its hit is counted
    subj = (m.subject or "").lower()
    for r in cfg.get("ignore_rules") or []:
        if not isinstance(r, dict) or not isinstance(r.get("id"), int):
            continue
        keys = {k: r[k] for k in ("sender", "sender_domain", "subject_has") if r.get(k)}
        if not keys:
            continue
        if "sender" in keys and addr != str(keys["sender"]).lower():
            continue
        if "sender_domain" in keys:
            d = str(keys["sender_domain"]).lower()
            if not (dom == d or dom.endswith("." + d)):
                continue
        if "subject_has" in keys:
            words = keys["subject_has"] if isinstance(keys["subject_has"], list) else [keys["subject_has"]]
            if not any(isinstance(w, str) and w and w.lower() in subj for w in words):
                continue
        return f"rule {r['id']}"
    return None


def probe(
    job_config: dict,
    cursor: MS.MailCursor | None,
    seen: Collection[str],  # ordered newest first when it comes from the lease
    *,
    allowlist_path: Path,
    state: ProbeState,
    body_fallback: Callable[[MS.MailMessage], str | None] | None = None,
    mail_root: Path | str = MS.DEFAULT_MAIL_ROOT,
    now: float | None = None,
    scan: Callable = MS.scan,
    launcher: Callable[[], None] = MS.launch_mail,
) -> ProbeResult:
    """One probe. Raises MailStoreError subclasses (the caller maps them: busy/timeout -> retry
    next run; format changed / unavailable -> watcher failing + incident) and ProbeConfigError."""
    now = time.time() if now is None else now
    enabled, allowed = read_allowlist(allowlist_path)
    if not enabled:
        raise ProbeConfigError("mail allowlist missing, empty or not enabled (setup session)")
    wanted = {a for a in job_config.get("accounts", []) if isinstance(a, str)}
    accounts = wanted & allowed
    if not accounts or accounts != wanted:
        raise ProbeConfigError("the watcher names an account that is not on the mail allowlist")

    owners = read_owner_addresses(allowlist_path)
    if cursor is None and not job_config.get("backfill"):
        return _baseline(accounts, seen, mail_root, now, scan, owners)

    res = scan(
        sorted(accounts), cursor, seen, mail_root=mail_root, batch=BATCH, now=now, owner_addresses=owners
    )
    out: list[ProbedMessage] = []
    hold_from: int | None = None
    partial = state.data["partial"]
    for m in res.messages:
        if m.partial or m.missing_body:
            first = float(partial.setdefault(m.message_id, now))
            if MS.partial_action(first, now) == "retry":
                if m.recheck:
                    # A Shelly label on an older message (below the cursor): never move the cursor
                    # back for it; the re-check finds it again next probe until it is seen.
                    continue
                # hold it: the cursor stays before it and the next probe reads it again
                hold_from = m.rowid if hold_from is None else min(hold_from, m.rowid)
                continue
            body = body_fallback(m) if body_fallback else None
            partial.pop(m.message_id, None)
            if body:
                m.body_text = body
                m.partial = m.missing_body = False
            else:
                out.append(ProbedMessage(m, "no_body", "body not available (Mail did not download it)"))
                continue
        else:
            partial.pop(m.message_id, None)
        why = filter_reason(m, job_config)
        out.append(ProbedMessage(m, "filtered" if why else "new", why or ""))
    new_cursor = res.cursor
    held = 0
    if hold_from is not None:
        # Do not move past a held message. Messages after it come back next time and are dropped
        # by the Message-ID dedupe (they are reported as seen now).
        held = sum(
            1
            for m in res.messages
            if (m.partial or m.missing_body) and not m.recheck and m.rowid >= hold_from
        )
        new_cursor = MS.MailCursor(hold_from - 1, res.cursor.file_id, res.cursor.since)
    # forget partial records older than a day (the message was handled or is gone)
    for k in [k for k, t in partial.items() if now - float(t) > 86400]:
        partial.pop(k, None)
    fs = MS.FreshnessState(launched_at=state.data.get("launched_at"))
    fresh = MS.check_freshness(res.newest_received, fs, now=now, launcher=launcher)
    state.data["launched_at"] = fs.launched_at
    return ProbeResult(out, new_cursor, False, res.has_more, fresh, held)


def _baseline(accounts: set[str], seen, mail_root, now: float, scan, owners=None) -> ProbeResult:
    """First run: walk the 7-day window once, record everything as seen, triage nothing."""
    cursor = None
    out: list[ProbedMessage] = []
    ids = dict.fromkeys(seen)  # keeps the lease's newest-first order (mail_store caps by it)
    has_more = False
    for _ in range(BASELINE_MAX_SCANS):
        res = scan(
            sorted(accounts), cursor, ids, mail_root=mail_root, batch=200, now=now, owner_addresses=owners
        )
        for m in res.messages:
            ids.update(dict.fromkeys(MS.seen_keys(m)))
            out.append(ProbedMessage(m, "baseline", "already in Mail when the watcher started"))
        cursor = res.cursor
        has_more = res.has_more
        if not has_more:
            break
    return ProbeResult(out, cursor or MS.MailCursor(), True, has_more, "unknown")
