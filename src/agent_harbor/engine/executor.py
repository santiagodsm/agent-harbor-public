"""Executor: stage 2 of the email path, plain code, no model (the design notes, 4, 5.1).

`decide` turns triage proposals into decisions. It is pure (no I/O) and is the allowlist:
- only the action types in POLICY exist; anything else is rejected (injection alarm, PA 5.3);
- every proposal must name an email of this batch (the model only sees keys m1, m2 ...);
- targets are fixed by code, never taken from the proposal: the proposal may only pick a role,
  `target` "default" or "family" (anything else is "default"); harbor-mac maps the role to
  The owner's iCloud calendar / Reminders list from ~/agent-harbor/config/harbor-mac-targets.json
  (task 0061: Home / Family, no Shelly calendar). Replies only to the email's own sender;
- fields are typed and length-limited (dates parse, enums match, text is cut);
- autonomy levels follow PA 4.1: silent (do it), tell (do it and say so), ask (Ask-the owner,
  bound to the exact payload), defer (recorded, not done: a phase not switched on), reject.
  send_reply is risky item 1 and is always `ask`.
- family writes (review fix): a reminder or event with target "family" lands in a list/calendar
  The owner shares with his family, and it is built from untrusted email text. It is `tell` (the
  coordinator posts a Pilot line with [Undo]), its title loses every URL and it carries no notes.
- no work caps (task 0143b, by design), except two
  SAFETY LIMITS restored by task 0144 (the owner 2026-11-17) because they guard actions that untrusted
  text (email, web pages, texts) triggers on its own, never work he asks for (his chat requests go
  through engine/act and awareness/list_routing, which have no limit):
  * FAMILY_WRITES_PER_DAY_SAFETY_LIMIT (5): family calendar / shared-list writes per local day,
    counted with today's family writes from the lease (`Policy.writes_today["family"]`). A write
    past it is recorded `defer` (not written) with a SAFETY_REASON_FAMILY reason; the digest lists
    the held items in one plain line (agent_harbor.safety_limits). The "default" role has no limit.
  * PROPOSALS_PER_RUN_SAFETY_LIMIT (60): proposals acted on per triage run. Every proposal past it
    is still shaped and recorded, as `defer` with a SAFETY_REASON_PROPOSALS reason (a
    rejected/invalid one stays rejected); the digest counts them in one plain line.
- event date bounds: start no earlier than yesterday and at most 400 days ahead; at most 14 days
  all-day or 24 h timed (harbor-mac enforces the same, OPERATIONS 13.1).

`Executor.perform` runs the allowed connector actions (harbor-mac) on the worker:
- an idempotency key per action (EngineStore.idempotency_key: type + target + payload);
- a local ledger records `started` BEFORE calling harbor-mac and the external id after, so a crash
  in between is seen on the next attempt as `outcome_unknown`;
- `outcome_unknown` is looked up before any retry: reminders and events carry the URL
  `harbor://action/<key>`, so the target list or calendar is searched for it. A mail draft or a
  send cannot be looked up and is NEVER retried (messages to third parties are never retried
  blind; the helper also burns each approval in its own ledger, OPERATIONS 13.2);
- harbor-mac exit 3 (`not_authorized`, or the helper is missing) marks that connector `failing`
  for the rest of the run and is reported (incident, no retry); exit 4 is a policy refusal
  (rejected, counted as an alarm); exit 5 is a timeout (outcome unknown, looked up next time).

Matters, asks and links are DB work and happen in the coordinator (engine/email_path.py).

Task 0085 (A4b, design 7.4): his access and autonomy settings come from the lease's verified
snapshot (`Policy.access`, else `awareness.access.current()`, which the worker daemon sets for the
engine step). `autonomy.reminder` / `autonomy.calendar_event` pick silent or tell (a family write
stays at least tell); `access.calendar.write` / `access.reminders.write` false defer those writes.
`engine-connectors.json` stays the hard off switch: off in the file beats on in the settings. The
risky types (send_reply, ask) keep their POLICY level whatever the settings say. No snapshot =
today's behaviour exactly.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from agent_harbor.awareness import access as ACC
from agent_harbor.awareness import settings_registry as REG
from agent_harbor.engine.store import EngineStore

log = logging.getLogger("agent_harbor.engine.executor")

TARGETS = ("default", "family")  # roles; harbor-mac's targets file names the calendars (task 0061)
HELPER_TIMEOUT_S = 30.0  # the helper's own hard timeout is 20 s
MAX_SEND_BODY = 1500  # fits the Ask approval text (ask.MAX_ACTION_TEXT = 2000) with headers
MAX_DRAFT_BODY = 4000

# ---- SAFETY LIMITS (task 0144). Not work caps: they apply only to actions driven by untrusted
# input (email / web / texts triage). Over a limit, nothing is dropped: the item is recorded as
# `defer` with one of the reasons below, and agent_harbor.safety_limits puts one plain line in the
# digest. tests/test_no_work_caps_0143.py allows exactly these (and incidents' close limit).
FAMILY_WRITES_PER_DAY_SAFETY_LIMIT = 5  # safety limit: family calendar/shared-list writes a day
PROPOSALS_PER_RUN_SAFETY_LIMIT = 60  # safety limit: proposals acted on per untrusted triage run
SAFETY_REASON_FAMILY = "safety limit: family writes"  # prefix of the `defer` reason (digest query)
SAFETY_REASON_PROPOSALS = "safety limit: proposals"

# PA 4.1 levels per action type. Every other type is rejected.
POLICY = {
    "matter_open": "tell",
    "reminder": "silent",
    "calendar_event": "silent",  # 'defer' while calendar writes are off (W20 turns them on)
    "draft_reply": "silent",
    "send_reply": "ask",  # risky item 1: always ask, even in auto
    "ask": "ask",
    "ignore": "silent",
}
# Reminders and events: the writes into the owner's (and his family's) lists and calendars.
WRITE_TYPES = ("reminder", "calendar_event")
FAMILY_LEVEL = "tell"  # family writes are announced with [Undo], never silent
EVENT_MAX_AHEAD_DAYS = 400
EVENT_MAX_ALLDAY = timedelta(days=14)
EVENT_MAX_TIMED = timedelta(hours=24)
# Anything that looks like a link: scheme://..., www...., mailto:...
_URL_RE = re.compile(r"(?i)\b(?:[a-z][a-z0-9+.-]{1,20}://\S*|www\.\S+|mailto:\S+)")


# Consistency (fix 2026-10-28): triage gives every item a relevance and, separately, proposals. A
# proposal that contradicts the item's own relevance is rejected: an email triage called "ignore"
# gets no matter, reminder, event, reply or question. "info" keeps every action: the line between info and act is soft,
# and a dated info email (an event announced, a renewal notice) may well deserve a reminder or an
# event; the autonomy levels and caps still apply. A hand-off (Shelly mailbox) is exempt: the owner
# asked for it to be handled, and the prompt tells triage to always open a matter for it.
IGNORE_BLOCKS = ("matter_open", "reminder", "calendar_event", "draft_reply", "send_reply", "ask")


def relevance_conflict(typ: str, relevance: str | None, handoff: bool = False) -> str | None:
    """The reject reason when a proposal contradicts triage's relevance for its item, else None."""
    if relevance == "ignore" and typ in IGNORE_BLOCKS and not handoff:
        return f"triage marked this item ignore; a {typ} contradicts that"
    return None


def allowed_levels(typ: str) -> set[str]:
    """Levels the coordinator accepts for a type: its policy level, `defer`, and for reminders and
    events also `tell` (a family write is announced; stricter than silent)."""
    base = POLICY.get(typ)
    if base is None:
        return set()
    return {base, "defer"} | ({FAMILY_LEVEL} if typ in WRITE_TYPES else set())


def strip_urls(text: str) -> str:
    return re.sub(r"\s{2,}", " ", _URL_RE.sub("", text)).strip()


# Connector each executable type needs (harbor-mac service names, `harbor-mac status`).
CONNECTOR = {
    "reminder": "harbor_mac:reminders",
    "calendar_event": "harbor_mac:calendars",
    "draft_reply": "harbor_mac:mail",
    "send_reply": "harbor_mac:mail",
}
PRIORITIES = ("low", "normal", "high", "urgent")
_KIND_RE = re.compile(r"[^a-z0-9 _-]+")
_EMAIL_RE = re.compile(r"^[^@\s<>\"',;]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class Item:
    """What the executor knows about one email (from the probe, never from the model)."""

    key: str  # m1, m2 ... as shown to triage
    message_id: str
    account: str
    mailbox: str
    sender_address: str
    sender_name: str
    subject: str
    handoff: bool = False  # in the Shelly mailbox: the owner said "handle this"
    kind: str = "mail"  # W20: "web" = a version of a watched page (no sender: never a reply)
    relevance: str | None = None  # triage's own verdict for this item: act | info | ignore


@dataclass
class Decision:
    type: str
    item_key: str | None
    message_id: str | None
    level: str  # silent | tell | ask | defer | reject
    reason: str
    target: str = ""
    payload: dict = field(default_factory=dict)
    key: str = ""  # idempotency key (sha256 hex)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Policy:
    calendar_writes: bool = False  # PA phase 2 (W20): calendar writes (to the configured targets)
    reminder_writes: bool = True  # W20: off until the permissions session (engine-connectors.json)
    today: date | None = None  # tests pin it; default: local today
    failing: frozenset[str] = frozenset()  # connectors known to be failing (from the coordinator)
    # writes already made today per role (from the coordinator's lease). Only "family" is read:
    # FAMILY_WRITES_PER_DAY_SAFETY_LIMIT (task 0144); the default role has no limit (task 0143b).
    writes_today: dict = field(default_factory=dict)
    # task 0085 (A4b): his settings for this run (None: the worker's current lease view)
    access: ACC.View | None = None


def level_for(typ: str, view: ACC.View) -> str:
    """The autonomy level of a type: POLICY, or his setting where the registry offers a choice.
    Risky types never move (design 9: neither instructions nor settings can lower them)."""
    base = POLICY[typ]
    if typ in REG.RISKY_TYPES or base == "ask":
        return base
    lvl = view.autonomy(typ)
    return lvl if lvl in allowed_levels(typ) else base


def _clip(v, n: int) -> str:
    return (v if isinstance(v, str) else "").strip()[:n]


def _day(v) -> str | None:
    if not isinstance(v, str) or not _DAY_RE.match(v.strip()):
        return None
    try:
        return date.fromisoformat(v.strip()).isoformat()
    except ValueError:
        return None


def _when(v) -> str | None:
    """YYYY-MM-DD, or an ISO date-time WITH an offset (harbor-mac refuses ambiguous local times)."""
    d = _day(v)
    if d:
        return d
    if not isinstance(v, str):
        return None
    s = v.strip().replace("Z", "+00:00")
    try:
        t = datetime.fromisoformat(s)
    except ValueError:
        return None
    if t.tzinfo is None:
        return None
    return t.isoformat(timespec="seconds")


def _date_of(v: str) -> date:
    return date.fromisoformat(v[:10])


# W20: the switch that keeps Shelly's own calendar and Reminders writes inert until the supervised
# permissions session (PA 6.7). Written by hand after the session (the design notes):
#   ~/agent-harbor/config/engine-connectors.json  {"calendar": true, "reminders": true}
# Missing, unreadable or not true = off: the action is recorded as `defer`, harbor-mac is not called.
CONNECTORS_FILE = "engine-connectors.json"


def read_connector_switch(path) -> dict[str, bool]:
    """{"calendar": bool, "reminders": bool}; anything but a JSON true is off (fail closed)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.loads(f.read(4096))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {k: data.get(k) is True for k in ("calendar", "reminders")}


# Task 0099 (N0, the 2026-10-29 night): hard off switches in the same file for the new
# outside-reaching paths. Unlike calendar/reminders (inert until the permissions session) these
# ship on: a key that is missing, or a missing file, leaves the path to its settings and kill
# switch; the JSON literal `false` turns it off whatever the settings say (off in the file beats
# on). A file that exists but cannot be read or is not an object turns all four off (fail closed,
# logged): someone edited it and the intent is unknown.
HARD_OFF_KEYS = ("mail_actions", "messages_read", "messages_send", "browser")


def read_hard_off(path) -> dict[str, bool]:
    """{key: True when that path is hard off} for HARD_OFF_KEYS."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.loads(f.read(4096))
    except FileNotFoundError:
        return {k: False for k in HARD_OFF_KEYS}
    except (OSError, ValueError) as e:
        log.warning("%s unreadable (%s): %s off", path, type(e).__name__, ", ".join(HARD_OFF_KEYS))
        return {k: True for k in HARD_OFF_KEYS}
    if not isinstance(data, dict):
        log.warning("%s is not a JSON object: %s off", path, ", ".join(HARD_OFF_KEYS))
        return {k: True for k in HARD_OFF_KEYS}
    return {k: data.get(k) is False for k in HARD_OFF_KEYS}


def hard_off(path, key: str) -> bool:
    """True when engine-connectors.json turns `key` off. Raises KeyError for an unknown key."""
    if key not in HARD_OFF_KEYS:
        raise KeyError(key)
    return read_hard_off(path)[key]


def _target(p: dict) -> str:
    """The role a proposal or payload asks for: "family" only when it says exactly that."""
    return "family" if p.get("target") == "family" else "default"


def upsert_on() -> bool:
    """Task 0132 (WP3): the calendar/reminder upsert ships with the `card_binding` switch (missing =
    on; `false` = the old create-only path within one tick)."""
    from agent_harbor.awareness import switches as SW

    return SW.enabled("card_binding")


def action_url(key: str) -> str:
    """The URL that marks an object as Shelly's action <key> (lookup after outcome_unknown)."""
    return f"harbor://action/{key}"


def mail_payload(to: list[str], subject: str, body: str) -> dict:
    """The exact message harbor-mac hashes (OPERATIONS 13.2): missing lists [], strings ""."""
    return {"to": list(to), "cc": [], "bcc": [], "subject": subject, "body": body, "from": ""}


def mail_hash(m: dict) -> str:
    """harbor-mac's payload hash: sha256 of the canonical JSON of the message plus action."""
    import hashlib

    body = {
        "action": "mail.send",
        "to": list(m.get("to") or []),
        "cc": list(m.get("cc") or []),
        "bcc": list(m.get("bcc") or []),
        "subject": m.get("subject") or "",
        "body": m.get("body") or "",
        "from": m.get("from") or "",
    }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def decide(proposals: list[dict], items: list[Item], policy: Policy | None = None) -> list[Decision]:
    """The allowlist. Pure: same input, same decisions (the coordinator can re-run it)."""
    policy = policy or Policy()
    view = policy.access if policy.access is not None else ACC.current()
    today = policy.today or date.today()
    by_key = {i.key: i for i in items}
    out: list[Decision] = []
    limits = _SafetyLimits(policy, "email" if any(i.kind == "mail" for i in items) else "web")
    for n, p in enumerate(proposals):
        typ = p.get("type") if isinstance(p, dict) else None
        ikey = p.get("item") if isinstance(p, dict) else None
        it = by_key.get(ikey) if isinstance(ikey, str) else None

        def reject(why: str, typ=typ, ikey=ikey, it=it) -> None:
            out.append(
                Decision(
                    str(typ)[:40] if typ else "?",
                    ikey if isinstance(ikey, str) else None,
                    it.message_id if it else None,
                    "reject",
                    why,
                )
            )

        if typ not in POLICY:
            reject("action type not allowed")
            continue
        if it is None:
            reject("names an email that was not in this batch")
            continue
        conflict = relevance_conflict(typ, it.relevance, it.handoff)
        if conflict:
            reject(conflict)
            continue
        level = level_for(typ, view)
        try:
            target, payload, level, why = _shape(typ, p, it, level, policy, today, view)
        except ValueError as e:
            reject(str(e))
            continue
        d = Decision(typ, it.key, it.message_id, level, why, target, payload)
        d.key = EngineStore.idempotency_key(typ, target, payload)
        conn = CONNECTOR.get(typ)
        if conn and conn in policy.failing and level in ("silent", "tell"):
            d.level, d.reason = "defer", f"{conn} is failing; needs a setup session"
        limits.apply(n, d)  # task 0144 safety limits (untrusted input only)
        out.append(d)
    return out


def _count(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


class _SafetyLimits:
    """Task 0144: the two executor safety limits for one decide / decide_text run. Pure."""

    def __init__(self, policy: Policy, source: str):
        self.family = _count(policy.writes_today.get("family"))  # today's family writes + this run
        self.source = source  # "email" / "text": only for the reason text

    def apply(self, n: int, d: Decision) -> None:
        """Hold `d` (level defer, a safety reason) when the n-th proposal is past the per-run
        limit, or when it is a family write past today's limit. Rejected and already deferred
        decisions are left alone; `ask` stays an ask past the family limit (his tap decides)."""
        if d.level in ("reject", "defer"):
            return
        if n >= PROPOSALS_PER_RUN_SAFETY_LIMIT:
            d.level = "defer"
            d.reason = (
                f"{SAFETY_REASON_PROPOSALS}: more than {PROPOSALS_PER_RUN_SAFETY_LIMIT} in one"
                f" {self.source} run; held, listed in the digest"
            )
            return
        if d.type in WRITE_TYPES and d.level in ("silent", "tell") and d.payload.get("target") == "family":
            if self.family >= FAMILY_WRITES_PER_DAY_SAFETY_LIMIT:
                d.level = "defer"
                d.reason = (
                    f"{SAFETY_REASON_FAMILY}: {self.family} family writes from {self.source} today"
                    f" (limit {FAMILY_WRITES_PER_DAY_SAFETY_LIMIT}); held, listed in the digest"
                )
            else:
                self.family += 1


def _shape(typ: str, p: dict, it: Item, level: str, policy: Policy, today: date, view=ACC.DEFAULT):
    """(target, payload, level, reason) with fixed targets and typed fields; ValueError = reject."""
    mid = it.message_id
    if typ == "matter_open":
        title = _clip(p.get("title"), 200)
        if not title:
            raise ValueError("a matter needs a title")
        due = _day(p.get("due_date"))
        nad = _day(p.get("next_action_date"))
        if p.get("due_date") and not due:
            raise ValueError("due_date is not YYYY-MM-DD")
        if p.get("next_action_date") and not nad:
            raise ValueError("next_action_date is not YYYY-MM-DD")
        if nad is None:  # every open matter has a next action date (PA 1.2)
            nad = (_date_of(due) - timedelta(days=2)) if due else today + timedelta(days=1)
            nad = max(nad, today).isoformat()
        prio = p.get("priority") if p.get("priority") in PRIORITIES else "normal"
        kind = _KIND_RE.sub("", _clip(p.get("kind"), 40).lower()).strip()[:40]
        payload = {
            "message_id": mid,
            "title": title,
            "kind": kind,
            "next_action": _clip(p.get("next_action"), 300) or "Follow up",
            "next_action_date": nad,
            "due_date": due,
            "priority": prio,
        }
        target = f"matter:email:{mid}" if it.kind == "mail" else f"matter:{it.kind}:{mid}:{title[:80]}"
        return target, payload, level, "handed over by Owner" if it.handoff else "triage"
    if typ == "reminder":
        title = _clip(p.get("title"), 200)
        when = _when(p.get("when"))
        if not title or not when:
            raise ValueError("a reminder needs a title and a valid date (with offset if timed)")
        if _date_of(when) < today - timedelta(days=1):
            raise ValueError("reminder date is in the past")
        tgt = _target(p)
        title, notes, level = _family_safe(tgt, title, _clip(p.get("notes"), 1000), level)
        payload = {
            "message_id": mid,
            "title": title,
            "due": when,
            "notes": notes,
            "target": tgt,
        }
        if not policy.reminder_writes:
            why = "reminders are off until the permissions session"
            return f"reminders:{tgt}", payload, "defer", why
        if not view.write("reminders"):  # task 0085: his setting (the file above still wins)
            why = "reminder writes are off (setting access.reminders.write)"
            return f"reminders:{tgt}", payload, "defer", why
        return f"reminders:{tgt}", payload, level, f"reminder in the {tgt} list"
    if typ == "calendar_event":
        title = _clip(p.get("title"), 200)
        all_day = bool(p.get("all_day"))
        start = _day(p.get("start")) if all_day else _when(p.get("start"))
        end = (_day(p.get("end")) or start) if all_day else _when(p.get("end"))
        if not title or not start or not end:
            raise ValueError("an event needs a title, a start and an end")
        if _date_of(start) < today - timedelta(days=1):
            raise ValueError("event date is in the past")
        if _date_of(start) > today + timedelta(days=EVENT_MAX_AHEAD_DAYS):
            raise ValueError(f"event starts more than {EVENT_MAX_AHEAD_DAYS} days ahead")
        if all_day:
            span = _date_of(end) - _date_of(start)
            limit, what = EVENT_MAX_ALLDAY, "14 days"
        else:
            try:
                span = datetime.fromisoformat(end) - datetime.fromisoformat(start)
            except TypeError:  # a plain date next to a date-time: compare the days
                span = _date_of(end) - _date_of(start)
            limit, what = EVENT_MAX_TIMED, "24 hours"
        if span < timedelta(0) or (not all_day and span == timedelta(0)):
            raise ValueError("event ends before it starts")
        if span > limit:
            raise ValueError(f"event longer than {what}")
        tgt = _target(p)
        title, notes, level = _family_safe(tgt, title, _clip(p.get("notes"), 1000), level)
        payload = {
            "message_id": mid,
            "title": title,
            "start": start,
            "end": end,
            "all_day": all_day,
            "notes": notes,
            "target": tgt,
        }
        if not policy.calendar_writes:
            why = "calendar writes are off (switch or job setting)"
            return f"calendar:{tgt}", payload, "defer", why
        if not view.write("calendar"):  # task 0085: his setting (the file above still wins)
            why = "calendar writes are off (setting access.calendar.write)"
            return f"calendar:{tgt}", payload, "defer", why
        return f"calendar:{tgt}", payload, level, f"event in the {tgt} calendar"
    if typ in ("draft_reply", "send_reply"):
        if it.kind != "mail":
            raise ValueError("a web page gets no replies")
        to = it.sender_address.strip()
        if not _EMAIL_RE.match(to):
            raise ValueError("the email's sender is not a plain address; no reply")
        subject = _clip(p.get("subject"), 300) or ("Re: " + it.subject)[:300]
        body = p.get("body") if isinstance(p.get("body"), str) else ""
        body = body.replace("\x00", "").strip()
        if not body:
            raise ValueError("a reply needs a body")
        limit = MAX_SEND_BODY if typ == "send_reply" else MAX_DRAFT_BODY
        if len(body) > limit:
            raise ValueError(f"reply body longer than {limit} characters")
        # Fixed target: only the email's own sender, whatever the proposal says.
        payload = {"message_id": mid, **mail_payload([to], subject, body)}
        why = "risky item 1: sending needs Owner's OK" if typ == "send_reply" else "draft only"
        return f"mail:{to.lower()}", payload, level, why
    if typ == "ask":
        q = _clip(p.get("question"), 600)
        if not q:
            raise ValueError("a question needs text")
        opts = [o.strip()[:40] for o in (p.get("options") or []) if isinstance(o, str) and o.strip()][:4]
        if len({o.lower() for o in opts}) != len(opts):
            opts = []
        payload = {"message_id": mid, "question": q, "options": opts}
        return "ask:owner", payload, level, "only Owner can decide"
    if typ == "ignore":
        return f"item:{mid}", {"message_id": mid, "reason": _clip(p.get("reason"), 300)}, level, "ignored"
    raise ValueError("action type not allowed")


def _family_safe(target: str, title: str, notes: str, level: str) -> tuple[str, str, str]:
    """A family write is seen by his family and comes from untrusted email text: no links in the
    title, no notes, and it is announced (tell, with [Undo]) instead of silent."""
    if target != "family":
        return title, notes, level
    title = strip_urls(title)
    if not title:
        raise ValueError("a family item needs a title without links")
    return title, "", FAMILY_LEVEL if level == "silent" else level


# ---- harbor-mac ------------------------------------------------------------------------------------


@dataclass
class HelperResult:
    code: int  # harbor-mac exit code (OPERATIONS 13.1): 0 ok, 3 not authorized, 4 refused, 5 timeout ...
    data: dict

    @property
    def ok(self) -> bool:
        return self.code == 0 and bool(self.data.get("ok", True))


# ---- the ledger (worker side) ----------------------------------------------------------------------


class Ledger:
    """One small JSON file per action key under the engine state dir (internal disk, 0700).
    Written before the helper is called and after it answers; survives a worker crash."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def _p(self, key: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("bad action key")
        return self.root / key[:2] / f"{key}.json"

    def get(self, key: str) -> dict | None:
        try:
            return json.loads(self._p(key).read_text())
        except (OSError, ValueError):
            return None

    def put(self, key: str, state: str, **extra) -> None:
        p = self._p(key)
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = p.with_suffix(".tmp")
        rec = {"state": state, **extra}
        tmp.write_text(json.dumps(rec, sort_keys=True))
        os.replace(tmp, p)  # atomic: a reader sees the old or the new record, never half


@dataclass
class Effect:
    key: str
    type: str
    state: str  # done | failed | outcome_unknown | rejected | skipped
    external_id: str | None = None
    code: int | None = None
    error: str | None = None
    connector: str | None = None
    # task 0132 (WP3 3.6b): created | updated | unchanged | linked (the upsert found it already there)
    upsert: str | None = None
    owner: str | None = None  # harbor | owner: whose item external_id is (linked = his)

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


class Helper(Protocol):
    """harbor-mac as the executor sees it (worker/engine_email.HarborMac runs the real binary)."""

    def call(
        self, group: str, cmd: str, params: dict | None = None, extra: list[str] | None = None
    ) -> HelperResult: ...


class Executor:
    def __init__(self, helper: Helper, ledger: Ledger):
        self.helper = helper
        self.ledger = ledger
        self.failing: set[str] = set()  # connectors that answered not_authorized during this run

    # -- connector actions (silent level) --

    def perform(self, decisions: list[Decision], known: dict[str, str] | None = None) -> list[Effect]:
        """Run every silent/tell connector action once. `known`: key -> state the coordinator already
        recorded (done / outcome_unknown / failed): those are never run again."""
        known = known or {}
        out = []
        for d in decisions:
            if d.level not in ("silent", "tell") or d.type not in (
                "reminder",
                "calendar_event",
                "draft_reply",
            ):
                continue
            if known.get(d.key) in ("done", "outcome_unknown", "failed", "rejected"):
                out.append(Effect(d.key, d.type, "skipped", error=f"already {known[d.key]}"))
                continue
            out.append(self._one(d))
        return out

    def _one(self, d: Decision) -> Effect:
        conn = CONNECTOR[d.type]
        if conn in self.failing:
            return Effect(d.key, d.type, "failed", error=f"{conn} is failing", connector=conn)
        prev = self.ledger.get(d.key)
        if prev and prev.get("state") == "done":
            return Effect(d.key, d.type, "done", external_id=prev.get("external_id"))
        if prev and prev.get("state") in ("started", "outcome_unknown"):
            # A previous attempt crashed or timed out between `started` and the answer.
            if d.type == "draft_reply":
                # a draft cannot be looked up; never made twice blindly
                self.ledger.put(d.key, "outcome_unknown")
                return Effect(d.key, d.type, "outcome_unknown", error="draft may exist; not retried")
            found = self._lookup(d)
            if found is None:
                return Effect(d.key, d.type, "outcome_unknown", error="lookup failed; retry later")
            if found:
                self.ledger.put(d.key, "done", external_id=found)
                return Effect(d.key, d.type, "done", external_id=found)
            # not there: the earlier attempt never landed, so a retry is safe
        if prev and prev.get("state") == "failed":
            return Effect(d.key, d.type, "failed", error=prev.get("error") or "failed before")
        self.ledger.put(d.key, "started")
        if d.type in ("reminder", "calendar_event") and upsert_on():
            return self._upsert(d)
        res = self._call(d)
        return self._settle(d, res)

    def _upsert(self, d: Decision) -> Effect:
        """Task 0132 (WP3 3.6b): one create path. Read the target first; update Harbor's own copy or
        link the owner's item instead of adding another (agent_harbor.mac_upsert)."""
        from agent_harbor import mac_upsert as U

        p = d.payload
        key = U.stable_key(
            source_key=p.get("source_key"),
            matter_id=p.get("matter_id"),
            item_key=d.item_key,
            url=action_url(d.key),
        )
        params = self._params(d)
        out = (
            U.upsert_event(self.helper, params, key=key)
            if d.type == "calendar_event"
            else U.upsert_reminder(self.helper, params, key=key)
        )
        if not out.ok:
            return self._settle(d, HelperResult(out.code or 1, out.data))
        self.ledger.put(d.key, "done", external_id=out.external_id, upsert=out.state, owner=out.owner)
        return Effect(
            d.key, d.type, "done", external_id=out.external_id, code=0, upsert=out.state, owner=out.owner
        )

    def _params(self, d: Decision) -> dict:
        """The `rem create` / `cal create` options of a reminder or event decision."""
        p = d.payload
        if d.type == "reminder":
            params = {"title": p["title"], "due": p["due"], "target": _target(p), "url": action_url(d.key)}
            if p.get("notes"):
                params["notes"] = p["notes"]
            return params
        params = {
            "title": p["title"],
            "start": p["start"],
            "end": p["end"],
            "target": _target(p),
            "url": action_url(d.key),
        }
        if p.get("all_day"):
            params["all-day"] = True
        if p.get("notes"):
            params["notes"] = p["notes"]
        if p.get("alarms"):  # task 0120 S1b: minutes before the start (harbor-mac 1.6.0)
            params["alarms"] = [str(int(m)) for m in p["alarms"]]
        return params

    def _call(self, d: Decision) -> HelperResult:
        p = d.payload
        if d.type == "reminder":
            params = {"title": p["title"], "due": p["due"], "target": _target(p), "url": action_url(d.key)}
            if p.get("notes"):
                params["notes"] = p["notes"]
            return self.helper.call("rem", "create", params)
        if d.type == "calendar_event":
            params = {
                "title": p["title"],
                "start": p["start"],
                "end": p["end"],
                "target": _target(p),
                "url": action_url(d.key),
            }
            if p.get("all_day"):
                params["all-day"] = True
            if p.get("notes"):
                params["notes"] = p["notes"]
            if p.get("alarms"):  # task 0120 S1b: minutes before the start (harbor-mac 1.6.0)
                params["alarms"] = [str(int(m)) for m in p["alarms"]]
            return self.helper.call("cal", "create", params)
        if d.type == "draft_reply":
            m = {k: p[k] for k in ("to", "cc", "bcc", "subject", "body", "from")}
            return self.helper.call("mail", "draft", m)
        raise ValueError(d.type)

    def _settle(self, d: Decision, res: HelperResult) -> Effect:
        conn = CONNECTOR[d.type]
        err = str(res.data.get("error") or "")[:200] or None
        if res.ok:
            ext = _external_id(d.type, res.data)
            self.ledger.put(d.key, "done", external_id=ext)
            return Effect(d.key, d.type, "done", external_id=ext, code=0)
        if res.code == 3:
            # not authorized / helper missing: the connector is failing, nothing retries it
            self.failing.add(conn)
            self.ledger.put(d.key, "failed", error=err)
            return Effect(d.key, d.type, "failed", code=3, error=err or "not_authorized", connector=conn)
        if res.code == 4:
            self.ledger.put(d.key, "failed", error=err)
            return Effect(d.key, d.type, "rejected", code=4, error=err or "refused")
        if res.code == 5 or res.code == 1:
            # the helper may or may not have saved it: look it up next time before any retry
            self.ledger.put(d.key, "outcome_unknown")
            return Effect(d.key, d.type, "outcome_unknown", code=res.code, error=err or "timeout")
        if res.code == 6:
            # e.g. target_calendar_missing: a setup problem, like not_authorized
            self.failing.add(conn)
            self.ledger.put(d.key, "failed", error=err)
            return Effect(d.key, d.type, "failed", code=6, error=err or "not_found", connector=conn)
        self.ledger.put(d.key, "failed", error=err)
        return Effect(d.key, d.type, "failed", code=res.code, error=err or f"exit {res.code}")

    def _lookup(self, d: Decision) -> str | bool | None:
        """Search the target list/calendar for the action URL. id (found), False (not there), None
        (could not look: the outcome stays unknown)."""
        url = action_url(d.key)
        if d.type == "reminder":
            res = self.helper.call("rem", "list", {"target": _target(d.payload), "include-completed": True})
            rows = res.data.get("reminders") if res.ok else None
        else:
            day = d.payload["start"][:10]
            frm = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            to = (date.fromisoformat(d.payload["end"][:10]) + timedelta(days=2)).isoformat()
            res = self.helper.call("cal", "events", {"from": frm, "to": to, "target": _target(d.payload)})
            rows = res.data.get("events") if res.ok else None
        if res.code == 3:
            self.failing.add(CONNECTOR[d.type])
        if not isinstance(rows, list):
            return None
        for r in rows:
            if isinstance(r, dict) and r.get("url") == url:
                return str(r.get("id") or url)
        return False

    # -- an approved send (its own task, after the owner's Approve) --

    def send(self, key: str, approval_id: str, message: dict) -> Effect:
        """mail.send with the approval id. Never retried: a crash after `started` is
        outcome_unknown for good (the helper's own ledger also refuses a second use)."""
        prev = self.ledger.get(key)
        if prev:
            st = prev.get("state")
            if st == "done":
                return Effect(key, "send_reply", "done", external_id=prev.get("external_id"))
            if st in ("started", "outcome_unknown"):
                self.ledger.put(key, "outcome_unknown")
                return Effect(key, "send_reply", "outcome_unknown", error="may have been sent; never retried")
            return Effect(key, "send_reply", "failed", error=prev.get("error") or "failed before")
        m = {
            k: message.get(k, [] if k in ("to", "cc", "bcc") else "")
            for k in ("to", "cc", "bcc", "subject", "body", "from")
        }
        self.ledger.put(key, "started")
        res = self.helper.call("mail", "send", m, extra=["--approval", approval_id])
        err = str(res.data.get("error") or "")[:200] or None
        if res.ok and res.data.get("sent"):
            self.ledger.put(key, "done", external_id=f"approval:{approval_id}")
            return Effect(key, "send_reply", "done", external_id=f"approval:{approval_id}", code=0)
        if res.code == 3:
            self.ledger.put(key, "failed", error=err)
            return Effect(
                key,
                "send_reply",
                "failed",
                code=3,
                error=err or "not_authorized",
                connector="harbor_mac:mail",
            )
        if res.code == 4 and err == "approval_used":
            # the helper's own ledger says this approval was already spent: an earlier attempt
            # may have sent it (our ledger was lost). Never retried.
            self.ledger.put(key, "outcome_unknown", error=err)
            return Effect(key, "send_reply", "outcome_unknown", code=4, error=err)
        if res.code == 4 or res.code == 2:
            # refused before anything left (approval_*, usage): nothing was sent
            self.ledger.put(key, "failed", error=err)
            return Effect(key, "send_reply", "rejected", code=res.code, error=err or "refused")
        # timeout, send_failed, internal error: Mail may or may not have sent it
        self.ledger.put(key, "outcome_unknown", error=err)
        return Effect(key, "send_reply", "outcome_unknown", code=res.code, error=err or "unknown")


def _external_id(typ: str, data: dict) -> str | None:
    if typ == "reminder":
        r = data.get("reminder")
        return str(r.get("id")) if isinstance(r, dict) and r.get("id") else None
    if typ == "calendar_event":
        e = data.get("event")
        return str(e.get("id")) if isinstance(e, dict) and e.get("id") else None
    if typ == "draft_reply":
        return str(data.get("payload_hash") or "")[:64] or None
    return None


# ==== text messages variant (task 0108 M2; the design notes, 7.2, 8) ==============
#
# `decide_text` is the allowlist for texts triage, pure like `decide`. Additions to the mail rules:
# - text_reply is risky item 1 (REG.RISKY_TYPES): fixed `ask` whatever autonomy.* says. The
#   recipient comes from the item (its handle, or its group chat), never from the proposal; the
#   payload goes to messages_send.propose (M4's card) in the coordinator, never straight to a send.
# - no text_reply to a short code or an unknown number, ever (reason `no_reply_target`): this kills
#   "reply STOP", "reply YES to confirm" and "text back your code". Group replies only while
#   access.messages.groups is on; SMS / RCS only while access.messages.sms is on.
# - relevance `ignore` allows only ignore, mark_handled and mute_chat.
# - texts from strangers: urgency capped at `today` (cap_text_urgency); no matter, no reply, no
#   question opened from their words; a reminder or event is announced (`tell`), never silent.
# - every title, reminder and event loses its links (strip_urls) and carries no notes: text from
#   texts is T3 (design 8 "Links").
# mark_handled and mute_chat are Agent Harbor side only (design 7.2): the coordinator applies them
# to text_chat; there is no Messages call behind them.

TEXT_POLICY = {
    "matter_open": "tell",
    "reminder": "silent",
    "calendar_event": "silent",
    "text_reply": "ask",  # risky item 1: always ask
    "ask": "ask",
    "ignore": "silent",
    "mark_handled": "silent",
    "mute_chat": "silent",
}
TEXT_IGNORE_ALLOWS = ("ignore", "mark_handled", "mute_chat")
TEXT_LOCAL_TYPES = ("mark_handled", "mute_chat")  # Agent Harbor side only, applied by the coordinator
STRANGER_KINDS = ("short_code", "unknown")
STRANGER_URGENCY_CAP = "today"
STRANGER_BLOCKED = ("matter_open", "text_reply", "ask")
MAX_TEXT_BODY = 1000  # = messages_send.MAX_BODY
URGENCY_ORDER = ("now", "today", "week", "fyi")


@dataclass
class TextItem:
    """What the executor knows about one text (from the probe, never from the model)."""

    key: str  # t1, t2 ... as shown to triage
    guid: str
    chat_guid: str
    handle: str
    sender_kind: str  # contact | short_code | unknown
    is_group: bool = False
    service: str = ""
    relevance: str | None = None
    needs_reply: bool = False

    @property
    def stranger(self) -> bool:
        return self.sender_kind not in ("contact",)

    @property
    def ref(self) -> str:
        return f"text:{self.guid}"


def cap_text_urgency(urgency: str | None, sender_kind: str) -> str:
    """Triage's urgency for a text; strangers never above `today` (design 4.3: a fake "fraud
    alert" can never wake him in quiet hours)."""
    u = urgency if urgency in URGENCY_ORDER else "fyi"
    if sender_kind != "contact" and URGENCY_ORDER.index(u) < URGENCY_ORDER.index(STRANGER_URGENCY_CAP):
        return STRANGER_URGENCY_CAP
    return u


def text_level_for(typ: str, view: ACC.View) -> str:
    base = TEXT_POLICY[typ]
    if typ in REG.RISKY_TYPES or base == "ask":
        return base
    lvl = view.autonomy(typ)
    return lvl if lvl in allowed_text_levels(typ) else base


def allowed_text_levels(typ: str) -> set[str]:
    """Levels the coordinator accepts for a texts decision type."""
    base = TEXT_POLICY.get(typ)
    if base is None:
        return set()
    out = {base, "defer"}
    if typ in WRITE_TYPES or typ in TEXT_LOCAL_TYPES:
        out |= {"silent", "tell"} if base in ("silent", "tell") else set()
    return out


def text_reply_problem(it: TextItem, *, groups: bool = True, sms: bool = True) -> str | None:
    """Why this text may not get a reply card (None: it may). Used by decide_text and again by
    the coordinator before it calls the send card."""
    if it.sender_kind in STRANGER_KINDS:
        return "no_reply_target: never a reply to a short code or an unknown number"
    if it.is_group and not groups:
        return "group replies are off (access.messages.groups)"
    if str(it.service).upper() in ("SMS", "RCS") and not sms:
        return "SMS replies are off (access.messages.sms)"
    if not it.chat_guid or (not it.is_group and not it.handle):
        return "no_reply_target: the text has no chat"
    return None


def decide_text(
    proposals: list[dict],
    items: list[TextItem],
    policy: Policy | None = None,
    *,
    groups: bool = True,
    sms: bool = True,
) -> list[Decision]:
    """The texts allowlist. Pure: same input, same decisions."""
    policy = policy or Policy()
    view = policy.access if policy.access is not None else ACC.current()
    today = policy.today or date.today()
    by_key = {i.key: i for i in items}
    out: list[Decision] = []
    limits = _SafetyLimits(policy, "text")
    for n, p in enumerate(proposals):
        typ = p.get("type") if isinstance(p, dict) else None
        ikey = p.get("item") if isinstance(p, dict) else None
        it = by_key.get(ikey) if isinstance(ikey, str) else None

        def reject(why: str, typ=typ, ikey=ikey, it=it) -> None:
            out.append(
                Decision(
                    str(typ)[:40] if typ else "?",
                    ikey if isinstance(ikey, str) else None,
                    it.ref if it else None,
                    "reject",
                    why,
                )
            )

        if typ not in TEXT_POLICY:
            reject("action type not allowed")
            continue
        if it is None:
            reject("names a text that was not in this batch")
            continue
        if it.relevance == "ignore" and typ not in TEXT_IGNORE_ALLOWS:
            reject(f"triage marked this text ignore; a {typ} contradicts that")
            continue
        if it.stranger and typ in STRANGER_BLOCKED:
            if typ == "text_reply":
                reject(text_reply_problem(it) or "no_reply_target")
            else:
                reject(f"from an unknown sender: no {typ} without Owner's tap")
            continue
        level = text_level_for(typ, view)
        try:
            target, payload, level, why = _shape_text(typ, p, it, level, policy, today, view, groups, sms)
        except ValueError as e:
            reject(str(e))
            continue
        d = Decision(typ, it.key, it.ref, level, why, target, payload)
        d.key = EngineStore.idempotency_key(typ, target, payload)
        conn = CONNECTOR.get(typ)
        if conn and conn in policy.failing and level in ("silent", "tell"):
            d.level, d.reason = "defer", f"{conn} is failing; needs a setup session"
        limits.apply(n, d)  # task 0144 safety limits (untrusted input only)
        out.append(d)
    return out


def _shape_text(typ, p, it: TextItem, level, policy, today, view, groups, sms):
    """(target, payload, level, reason) for a texts proposal; ValueError = reject."""
    if typ == "text_reply":
        why = text_reply_problem(it, groups=groups, sms=sms)
        if why:
            raise ValueError(why)
        if not it.needs_reply:
            raise ValueError("triage said this text needs no reply")
        body = p.get("body") if isinstance(p.get("body"), str) else ""
        body = body.replace("\x00", "").strip()
        if not body:
            raise ValueError("a reply needs a body")
        if len(body) > MAX_TEXT_BODY:
            raise ValueError(f"reply body longer than {MAX_TEXT_BODY} characters")
        if _URL_RE.search(body):
            raise ValueError("a suggested reply with a link is never proposed")
        # Fixed recipient: the item's own chat (a group) or sender (direct), whatever the proposal says.
        payload = {
            "guid": it.guid,
            "chat": it.chat_guid if it.is_group else "",
            "to": "" if it.is_group else it.handle,
            "body": body,
            "service": it.service,
        }
        return f"text:{it.chat_guid}", payload, "ask", "risky item 1: sending needs Owner's OK"
    if typ in TEXT_LOCAL_TYPES:
        payload = {"guid": it.guid, "chat": it.chat_guid, "reason": strip_urls(_clip(p.get("reason"), 300))}
        what = "muted on Agent Harbor's side" if typ == "mute_chat" else "marked handled"
        return f"text_chat:{it.chat_guid}", payload, level, what
    if typ == "ignore":
        why = strip_urls(_clip(p.get("reason"), 300))
        return f"item:{it.ref}", {"message_id": it.ref, "reason": why}, level, "ignored"
    # matter_open, reminder, calendar_event, ask: the mail shapes with the text's ref, no links, no notes
    shim = Item(
        key=it.key,
        message_id=it.ref,
        account="",
        mailbox="",
        sender_address="",
        sender_name="",
        subject="",
        kind="text",
        relevance=it.relevance,
    )
    q = dict(p)
    for k in ("title", "next_action", "question"):
        if isinstance(q.get(k), str):
            q[k] = strip_urls(q[k])
    q.pop("notes", None)
    target, payload, level, why = _shape(typ, q, shim, level, policy, today, view)
    if typ in WRITE_TYPES and it.stranger and level == "silent":
        level = "tell"  # a write from a stranger's words is announced, never silent
    return target, payload, level, why
