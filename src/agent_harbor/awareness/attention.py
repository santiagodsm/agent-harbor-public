"""Attention: every producer submits a signal; the policy decides push, brief, weekly or silent
(the design notes; task 0077 P1 write side, owner A7 0083 for decision and delivery).

P1 contract:
    Signal                                   dataclass, the design 6.2 fields a producer sets
    submit(c, sig) -> (signal_id, created)   INSERT into `signal`; the same (person, dedupe_key)
                                             is one signal: a second submit returns the first id
                                             and created=False
    tick(co, now) -> None                    hook (Coordinator.maintenance, every minute, switch
                                             `attention_delivery`): A7's decision and delivery

A7 (task 0083) fills `tick`: `decide()` (pure, design 6.2 order), delivery of pushes with
[Useful] [Not for me] (gateway/attention_buttons.py), the rate limit (push.max_per_hour/day), quiet
hours (setting `quiet_hours`), a Pushover copy only for `now` pushes, and the feedback weights
(`feedback()`, 2 x "not for me" = one level down + an instruction card). With
`attention_delivery: false` the hook does not run and the producers send directly as before.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from agent_harbor.awareness import _db

log = logging.getLogger("agent_harbor.awareness.attention")

URGENCIES = ("now", "today", "week", "fyi")
SOURCES = (
    "mail",
    "calendar",
    "tracker",
    "matter",
    "reminders",
    "web",
    "alert",
    "job",
    # task 0099 (N0): the 2026-10-29 night's producers (PRODUCERS below) and S4 / F1
    "texts",
    "travel",
    "subscriptions",
    "school",
    "weather",
    "actions",
    "failure",
    "family",  # task 0140 (WP9): the Family Folder bridge
)
MAX_TITLE = 300
MAX_WHY = 500

AVAILABLE_OPS: frozenset[str] = frozenset()
ARGS: dict = {}
PREVIEW_KINDS: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Signal:
    caller: str  # the agent that produced it ('shelly', ...) or the job's caller
    scope: str  # 'personal:<person>' | 'family:shared' | ...
    owner: str  # the human owner of the scope
    person: str  # whose attention it is
    source: str  # one of SOURCES
    category: str  # e.g. 'mail:bill', 'calendar:moved', 'tracker:nudge'
    ref: str  # seen_item / event / tracker / matter id
    title: str  # one line, Shelly's text
    urgency: str  # one of URGENCIES
    why: str = ""
    due_at: str | None = None
    dedupe_key: str = ""  # "" = derived from source, category and ref

    def key(self) -> str:
        if self.dedupe_key:
            return self.dedupe_key[:200]
        raw = f"{self.source}|{self.category}|{self.ref}"
        return "auto:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _check(sig: Signal) -> None:
    for name in ("caller", "scope", "owner", "person", "category", "ref"):
        v = getattr(sig, name)
        if not isinstance(v, str) or not v.strip() or len(v) > 200:
            raise ValueError(f"signal {name} is required (<= 200 chars)")
    if sig.source not in SOURCES:
        raise ValueError(f"signal source must be one of {', '.join(SOURCES)}")
    if sig.urgency not in URGENCIES:
        raise ValueError(f"signal urgency must be one of {', '.join(URGENCIES)}")
    if not isinstance(sig.title, str) or not sig.title.strip() or "\n" in sig.title:
        raise ValueError("signal title must be one non-empty line")


def submit(c, sig: Signal) -> tuple[int, bool]:
    """Record one signal. Returns (signal_id, created). Raises ValueError for a malformed signal."""
    _check(sig)
    key = sig.key()
    now = _db.now_iso(c)

    def run(conn) -> tuple[int, bool]:
        cur = conn.execute(
            "INSERT INTO signal (caller, scope, owner, person, source, category, ref, title, why,"
            " urgency, due_at, dedupe_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT (person, dedupe_key) DO NOTHING",
            (
                sig.caller,
                sig.scope,
                sig.owner,
                sig.person,
                sig.source,
                sig.category[:100],
                sig.ref[:200],
                sig.title.strip()[:MAX_TITLE],
                (sig.why or "")[:MAX_WHY],
                sig.urgency,
                sig.due_at,
                key,
                now,
            ),
        )
        if cur.rowcount == 1:
            return int(cur.lastrowid), True
        row = conn.execute(
            "SELECT signal_id FROM signal WHERE person=? AND dedupe_key=?", (sig.person, key)
        ).fetchone()
        return int(row[0]), False

    return _db.write(c, run)


# ==== task 0099 (N0): attention producers of the 2026-10-29 night ==================================
#
# A producer is `fn(co, now) -> list[Signal]` in its package's module, plain code (no model, no
# process, no HTTP: it reads what its package stored). `run_producers` (hook `attention_producers`,
# every 60 s) calls each one whose switch is on and submits what it returns; a signal whose source
# is not the producer's is dropped with a log line. Each is a no-op ([]) until its package fills
# it. The decision and delivery stay A7's (`tick`).


@dataclass(frozen=True)
class Producer:
    name: str
    module: str
    func: str
    switch: str
    source: str  # the one SOURCES value its signals carry


PRODUCERS: tuple[Producer, ...] = (
    Producer("texts", "agent_harbor.messages", "attention_signals", "messages_watch", "texts"),  # M2
    Producer("travel", "agent_harbor.travel", "attention_signals", "travel", "travel"),  # S2
    Producer(
        "subscriptions", "agent_harbor.subscriptions", "attention_signals", "subscriptions", "subscriptions"
    ),  # S3
    Producer("school", "agent_harbor.school", "attention_signals", "school", "school"),  # S1
    Producer("weather", "agent_harbor.weather", "attention_signals", "weather", "weather"),  # W1
    Producer(
        "family", "agent_harbor.family_folder", "attention_signals", "family_folder", "family"
    ),  # WP9 0140
)


def run_producers(co, now, producers: tuple[Producer, ...] | None = None, switches=None) -> dict[str, int]:
    """Call every producer whose switch is on; submit its signals. Returns {name: new signals}.
    Never raises (a producer bug is logged and skipped)."""
    import importlib

    from agent_harbor.awareness import switches as SW

    sw = switches or SW.default()
    out: dict[str, int] = {}
    for p in PRODUCERS if producers is None else producers:
        try:
            if not sw.enabled(p.switch):
                continue
            fn = getattr(importlib.import_module(p.module), p.func, None)
            if not callable(fn):
                continue
            n = 0
            for sig in fn(co, now) or ():
                if not isinstance(sig, Signal) or sig.source != p.source:
                    log.warning("attention producer %s: dropped a signal with a wrong source", p.name)
                    continue
                try:
                    _, created = submit(co.db, sig)
                    n += 1 if created else 0
                except ValueError as e:
                    log.warning("attention producer %s: malformed signal dropped (%s)", p.name, e)
            out[p.name] = n
        except Exception:  # noqa: BLE001 - one producer must not stop the others
            log.exception("attention producer %s failed", p.name)
    return out


# ==== A7 (task 0083): decision and delivery =========================================================
#
# Plain code in the coordinator tick (CLAUDE.md Rule 1: no model, no process). The decision order is
# design 6.2: instruction, learned level shift, quiet hours, urgency, rate limit. A decided signal
# keeps state 'new' until it is delivered: a push is sent now ('sent'); brief/weekly/silent rows
# wait for the today/week summary, which folds them ('folded'). A 'drop' is 'dropped' at once.
# Summary rows (category 'summary:*', written by awareness/summaries.py) are never decided here.

LEVELS = URGENCIES  # index 0 = loudest
QUIET_DEFAULT = "22:00-07:00"
QUIET_DEADLINE_S = 12 * 3600  # quiet hours: a deadline within 12 h may still push
EARLY_HOUR = 9  # quiet hours: something starting before 09:00 tomorrow may still push
STALE_PUSH_S = 6 * 3600  # an undecided 'now' older than this goes to the brief, never a late ping
WEEK_S = 7 * 86400
SECURITY_WORDS = ("security", "fraud")
MAX_PER_TICK = 50
NOT_FOR_ME_SHIFT_AT = 2  # 2 x "not for me" on a category = one level down + an instruction card
USEFUL_SHIFT_AT = 3  # 3 x "useful" on a week category = one level up (capped at 'today')
SUMMARY_PREFIX = "summary:"
INSTRUCTION_MARK = "(attention category {cat})"  # the machine-checkable tail of a feedback card
OUT_KIND = "attention:"  # outbound_message.kind of a push: attention:<signal_id>
CB = "an:"  # callback data prefix (gateway/attention_buttons.py)
PUSHOVER_MAX_INFLIGHT = 2
MAX_PER_DAY = 4  # task 0133 (WP4, design 3.8): default daily push cap (was 12); setting push.max_per_day

_PUSHOVER_INFLIGHT = 0
_PUSHOVER_LOCK = threading.Lock()


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo is not None else d.replace(tzinfo=UTC)


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_quiet(raw) -> tuple[time, time]:
    """'22:00-07:00' -> (22:00, 07:00). A bad value falls back to the default window."""
    try:
        a, b = str(raw).split("-", 1)
        h1, m1 = (int(x) for x in a.strip().split(":"))
        h2, m2 = (int(x) for x in b.strip().split(":"))
        return time(h1, m1), time(h2, m2)
    except (ValueError, TypeError):
        return time(22, 0), time(7, 0)


def in_quiet(now: datetime, tz: str, window: tuple[time, time]) -> bool:
    t = now.astimezone(ZoneInfo(tz)).time()
    start, end = window
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end


def setting(c, person: str, scope: str, key: str, fallback=None):
    """The effective setting (A4a's table, else the registry default); never raises."""
    try:
        from agent_harbor.awareness import settings as S

        v = S.effective(c, person, scope, key)
    except Exception:  # noqa: BLE001 - a settings problem must never stop the policy
        return fallback
    return fallback if v is None else v


def quiet_now(c, person: str, scope: str, now: datetime, tz: str) -> bool:
    """His quiet hours through A4a's reader (`settings.in_quiet_hours`, task 0091 I1); a settings
    problem falls back to the default window and never stops the policy."""
    try:
        from agent_harbor.awareness import settings as S

        return S.in_quiet_hours(c, person, scope, now, tz)
    except Exception:  # noqa: BLE001
        return in_quiet(now, tz, parse_quiet(QUIET_DEFAULT))


def tz_for(c, person: str, scope: str, cfg=None) -> str:
    tz = setting(c, person, scope, "timezone")
    if not tz:
        tz = getattr(cfg, "matters_tz", "") if cfg is not None else ""
    if not tz:
        from agent_harbor.engine.jobs import local_tz_name

        tz = local_tz_name()
    try:
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        return "UTC"
    return tz


def person_for(c, scope: str) -> str:
    """The person of a scope, resolved once (profile first, else the scope's name)."""
    try:
        from agent_harbor.profile import person_of_scope

        conn = c if isinstance(c, sqlite3.Connection) else c.conn
        p = person_of_scope(conn, scope)
    except Exception:  # noqa: BLE001
        p = None
    if p:
        return p
    from agent_harbor.engine.budget import owner_of

    return owner_of(scope)


def shifted(urgency: str, shift: int) -> str:
    """Apply a learned level shift: negative = quieter. +1 never makes anything louder than
    'today' (design 6.2: capped at today), and a 'now' is never made quieter than 'fyi'."""
    i = LEVELS.index(urgency) if urgency in LEVELS else LEVELS.index("fyi")
    j = min(len(LEVELS) - 1, max(0, i - int(shift or 0)))
    if shift > 0 and urgency != "now":
        j = max(j, LEVELS.index("today"))
    return LEVELS[j]


@dataclass
class Budget:
    """Push counts for the rate limit (design 6.2 step 6)."""

    hour: int = 0
    day: int = 0
    max_hour: int = 4
    max_day: int = 4  # task 0133 (WP4, design 3.8): 12 -> 4 a day

    def full(self) -> bool:
        return self.hour >= self.max_hour or self.day >= self.max_day


def quiet_exception(sig, now: datetime, tz: str) -> str | None:
    """Why a 'now' may still push in quiet hours (decision 3), or None."""
    cat = str(sig["category"] or "").lower()
    if any(w in cat for w in SECURITY_WORDS):
        return "security"
    due = _parse(sig["due_at"])
    if due is not None:
        if 0 <= (due - now).total_seconds() <= QUIET_DEADLINE_S:
            return "deadline"
        loc = now.astimezone(ZoneInfo(tz))
        # the next 09:00 after this night ("before 09:00 tomorrow"): before midnight = tomorrow,
        # after midnight = this morning
        day = loc.date() + (timedelta(days=1) if loc.hour >= 12 else timedelta())
        early = datetime.combine(day, time(EARLY_HOUR)).replace(tzinfo=ZoneInfo(tz))
        if now <= due < early:
            return "early_start"
    return None


def decide(
    sig,
    *,
    now: datetime,
    tz: str,
    quiet: bool,
    shift: int = 0,
    instruction_id: int | None = None,
    budget: Budget | None = None,
    first_start: bool = False,
) -> tuple[str, str, str]:
    """(decision, decided_by, effective urgency) for one signal row (any mapping with the design
    6.2 fields). Pure: the caller reads the weight, instruction and counts."""
    if instruction_id is not None:
        return "drop", f"instruction:{instruction_id}", sig["urgency"]
    urg = shifted(sig["urgency"], shift)
    by_shift = urg != sig["urgency"]
    if urg == "now":
        created = _parse(sig["created_at"])
        if first_start and quiet:
            return "brief", "policy:first_start", urg
        if created is not None and (now - created).total_seconds() > STALE_PUSH_S:
            return "brief", "policy:stale", urg
        if quiet and quiet_exception(sig, now, tz) is None:
            return "brief", "policy:quiet", urg
        if budget is not None and budget.full():
            return "brief", "policy:rate", urg
        return "push", "feedback" if by_shift else "policy:now", urg
    if urg == "today":
        return "brief", "feedback" if by_shift else "policy:today", urg
    if urg == "week":
        due = _parse(sig["due_at"])
        if due is None or (due - now).total_seconds() <= WEEK_S:
            return "brief", "feedback" if by_shift else "policy:week", urg
        return "weekly", "feedback" if by_shift else "policy:week", urg
    return "silent", "feedback" if by_shift else "policy:fyi", urg


def weight(c, person: str, scope: str, category: str) -> dict:
    rows = _db.rows(
        c,
        "SELECT useful, not_for_me, level_shift FROM attention_weight"
        " WHERE person=? AND scope=? AND category=?",
        (person, scope, category),
    )
    if not rows:
        return {"useful": 0, "not_for_me": 0, "level_shift": 0}
    r = rows[0]
    return {"useful": int(r[0]), "not_for_me": int(r[1]), "level_shift": int(r[2])}


def instruction_for(c, person: str, scope: str, category: str) -> int | None:
    """An active attention instruction that names this category (the card's machine tail)."""
    try:
        rows = _db.rows(
            c,
            "SELECT instruction_id, text FROM instruction WHERE person=? AND scope=? AND domain='attention'"
            " AND status='active' ORDER BY instruction_id",
            (person, scope),
        )
    except sqlite3.Error:
        return None
    tail = INSTRUCTION_MARK.format(cat=category)
    for iid, text in rows:
        if str(text).rstrip(" .").endswith(tail):
            return int(iid)
    return None


def push_counts(c, person: str, now: datetime, tz: str) -> tuple[int, int]:
    """Pushes sent in the last hour and in this local day (one person, every scope)."""
    loc = now.astimezone(ZoneInfo(tz))
    midnight = datetime.combine(loc.date(), time(0)).replace(tzinfo=ZoneInfo(tz))
    rows = _db.rows(
        c,
        "SELECT SUM(CASE WHEN sent_at >= ? THEN 1 ELSE 0 END), SUM(CASE WHEN sent_at >= ? THEN 1 ELSE 0 END)"
        " FROM signal WHERE person=? AND decision='push' AND state='sent'",
        (_iso(now - timedelta(hours=1)), _iso(midnight), person),
    )
    r = rows[0] if rows else (0, 0)
    return int(r[0] or 0), int(r[1] or 0)


def _caps(c, person: str, scope: str) -> tuple[int, int]:
    def num(key: str, d: int) -> int:
        v = setting(c, person, scope, key, d)
        return int(v) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else d

    return num("push.max_per_hour", 4), num("push.max_per_day", MAX_PER_DAY)


# ---- delivery ----------------------------------------------------------------------------------------


def chat_for(db, person: str, cfg=None) -> int | None:
    """The person's private chat (Telegram user id). The profile first, else the owner's id."""
    try:
        from agent_harbor.profile import ProfileStore

        uid = ProfileStore(db).user_for_person(person)
    except Exception:  # noqa: BLE001
        uid = None
    if uid is None and cfg is not None and getattr(cfg, "authorized_user_id", None):
        uid = int(cfg.authorized_user_id)
    return uid


def place(db, chat: int, sig=None) -> tuple[int | None, int]:
    """(thread, conversation) for a proactive message: a matter's own topic, else the Matters
    topic (Shelly's proactive topic), else the General chat."""
    from agent_harbor.gateway.matters_topic import SHELLY, THREAD_PREFIX, TOPIC_KEY

    if sig is not None and sig["source"] == "matter" and str(sig["ref"]).isdigit():
        own = db.topic_by_key(chat, f"{THREAD_PREFIX}{int(sig['ref'])}")
        if own is not None:
            t = own["message_thread_id"]
            return t, int(
                db.conversation_for(chat, t, own["topic_key"], own["name"], SHELLY)["conversation_id"]
            )
    topic = db.topic_by_key(chat, TOPIC_KEY)
    if topic is not None:
        t = topic["message_thread_id"]
        return t, int(db.conversation_for(chat, t, TOPIC_KEY, topic["name"], SHELLY)["conversation_id"])
    return None, int(db.conversation_for(chat, None, None, "General", SHELLY)["conversation_id"])


def feedback_row(signal_id: int) -> list[dict]:
    return [
        {"text": "Useful", "callback_data": f"{CB}u:{signal_id}"},
        {"text": "Not for me", "callback_data": f"{CB}n:{signal_id}"},
    ]


def push_markup(sig) -> dict:
    rows: list[list[dict]] = []
    if sig["source"] == "matter" and str(sig["ref"]).isdigit():
        from agent_harbor.gateway.matters_topic import CB_MATTER

        mid = int(sig["ref"])
        rows.append(
            [
                {"text": "Done", "callback_data": f"{CB_MATTER}{mid}:k"},
                {"text": "Snooze", "callback_data": f"{CB_MATTER}{mid}:s"},
            ]
        )
    rows.append(feedback_row(int(sig["signal_id"])))
    return {"inline_keyboard": rows}


def push_text(sig) -> str:
    from agent_harbor.agents import pilot_says

    text = str(sig["title"])
    if sig["why"]:
        text += f"\n{str(sig['why'])[:MAX_WHY]}"
    return pilot_says(text)


def _pushover_copy(cred_path, title: str, message: str) -> None:
    """Pushover copy of a 'now' push (decision: only for now). Runs in its own daemon thread
    (the tick is on the event loop): the credentials read and the HTTPS call have timeouts, at
    most PUSHOVER_MAX_INFLIGHT at a time, and a failure is only logged."""
    global _PUSHOVER_INFLIGHT
    with _PUSHOVER_LOCK:
        if _PUSHOVER_INFLIGHT >= PUSHOVER_MAX_INFLIGHT:
            log.info("pushover copy skipped: %d already in flight", _PUSHOVER_INFLIGHT)
            return
        _PUSHOVER_INFLIGHT += 1

    def run() -> None:
        global _PUSHOVER_INFLIGHT
        try:
            from agent_harbor import incidents

            creds = incidents.pushover_credentials(cred_path)
            if creds is None:
                log.info("pushover copy skipped: no credentials")
                return
            ok = incidents.send_pushover(creds, title, message, 0, timeout=10.0)
            log.info("pushover copy %s", "sent" if ok else "refused")
        except Exception as e:  # noqa: BLE001
            log.warning("pushover copy failed (%s)", type(e).__name__)
        finally:
            with _PUSHOVER_LOCK:
                _PUSHOVER_INFLIGHT -= 1

    threading.Thread(target=run, name="attention-pushover", daemon=True).start()


PUSHOVER = _pushover_copy  # tests replace it


def deliver_push(co, sig, urgency: str, after: list | None = None) -> int | None:
    """Queue one push (inside the caller's transaction). Returns the outbound id. The Pushover copy
    of a 'now' push goes into `after` (run by the caller once the transaction committed: review
    round 1, finding 14); without `after` it is sent at once."""
    db = co.db
    chat = chat_for(db, sig["person"], co.cfg)
    if chat is None:
        return None
    thread, conv = place(db, chat, sig)
    oid = db.enqueue_outbound(
        chat,
        thread,
        push_text(sig),
        conv,
        None,
        f"{OUT_KIND}{sig['signal_id']}",
        reply_markup=push_markup(sig),
    )
    if urgency == "now" and setting(db, sig["person"], sig["scope"], "push.pushover_copy", True) is True:
        cred = getattr(co.cfg, "pushover_env", None)
        if cred is not None:
            title = str(sig["title"])[:900]
            if after is None:
                PUSHOVER(cred, "Shelly", title)
            else:
                after.append(lambda: PUSHOVER(cred, "Shelly", title))
    return oid


def delivery_on() -> bool:
    """Switch `attention_delivery` (fail closed: a missing or unreadable file = off)."""
    from agent_harbor.awareness import switches as SW

    return SW.enabled("attention_delivery")


def submit_all(co, sigs, source: str) -> int:
    """Producers without an older direct path (calendar, trackers): submit each signal; with
    `attention_delivery` off, send each new one directly (review round 1, finding 4). Returns how
    many signals were new. A malformed signal is logged and skipped."""
    db = co.db
    n = 0
    direct = not delivery_on()
    for s in sigs:
        try:
            sid, created = submit(db, s)
        except ValueError as e:  # a malformed signal is a bug there, never a reason to lose the run
            log.warning("%s: signal refused: %s", source, e)
            continue
        n += int(created)
        if created and direct:
            try:
                send_direct(co, sid, db.clock())
            except Exception:  # noqa: BLE001 - the signal is stored; sending must not break the run
                log.exception("%s: direct send of signal %s failed", source, sid)
    return n


def send_direct(co, signal_id: int, now: datetime) -> str:
    """`attention_delivery` off: one signal sent through the plain outbound path, no policy, no rate
    limit, no Pushover copy. Quiet hours are kept (the design 6.2 exceptions still push); `fyi`
    stays silent. The signal is marked decided (decided_by 'direct:*') so turning the policy on
    later never pushes it again. Returns the decision."""
    db = co.db
    with db.tx() as c:
        sig = signal(c, signal_id)
        if sig is None or sig["state"] != "new" or sig["decision"] is not None:
            return "none"
        person, scope = sig["person"], sig["scope"]
        tz = tz_for(c, person, scope, co.cfg)
        if sig["urgency"] == "fyi":
            decision, by = "silent", "direct:fyi"
        elif quiet_now(c, person, scope, now, tz) and quiet_exception(sig, now, tz) is None:
            decision, by = "brief", "direct:quiet"
        else:
            oid = deliver_push(co, sig, "direct", after=[])
            if oid is not None:
                c.execute(
                    "UPDATE signal SET decision='push', decided_by='direct', state='sent', sent_at=?,"
                    " message_id=? WHERE signal_id=? AND state='new'",
                    (_iso(now), oid, signal_id),
                )
                return "push"
            decision, by = "brief", "direct:no_chat"
        c.execute(
            "UPDATE signal SET decision=?, decided_by=? WHERE signal_id=? AND state='new'",
            (decision, by, signal_id),
        )
        return decision


def tick(co, now) -> None:
    """Hook (every 60 s, switch `attention_delivery`): decide every new signal and send the pushes.
    Plain code; one transaction per signal so a bad row never blocks the others."""
    db = co.db
    first = not getattr(co, "_attention_started", False)
    co._attention_started = True
    rows = db.query(
        "SELECT * FROM signal WHERE state='new' AND decision IS NULL AND category NOT LIKE ?"
        " ORDER BY signal_id LIMIT ?",
        (SUMMARY_PREFIX + "%", MAX_PER_TICK),
    )
    for sig in rows:
        after: list = []
        try:
            with db.tx() as c:
                _one(co, c, sig, now, first, after)
        except Exception:  # noqa: BLE001 - one bad signal must not stop the rest
            log.exception("signal %s: decision failed", sig["signal_id"])
            continue
        for fn in after:  # committed: the Pushover copy of a push that really is queued
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("signal %s: pushover copy failed", sig["signal_id"])


def _one(co, c, sig, now: datetime, first: bool, after: list | None = None) -> None:
    person, scope = sig["person"], sig["scope"]
    tz = tz_for(c, person, scope, co.cfg)
    quiet = quiet_now(c, person, scope, now, tz)
    w = weight(c, person, scope, sig["category"])
    hour, day = push_counts(c, person, now, tz)
    mh, md = _caps(c, person, scope)
    decision, by, urg = decide(
        sig,
        now=now,
        tz=tz,
        quiet=quiet,
        shift=w["level_shift"],
        instruction_id=instruction_for(c, person, scope, sig["category"]),
        budget=Budget(hour, day, mh, md),
        first_start=first,
    )
    stamp = _iso(now)
    if decision == "push":
        oid = deliver_push(co, sig, urg, after)
        if oid is None:
            decision, by = "brief", "policy:no_chat"
        else:
            c.execute(
                "UPDATE signal SET decision='push', decided_by=?, state='sent', sent_at=?, message_id=?"
                " WHERE signal_id=? AND state='new'",
                (by, stamp, oid, sig["signal_id"]),
            )
            return
    state = "dropped" if decision == "drop" else "new"
    c.execute(
        "UPDATE signal SET decision=?, decided_by=?, state=? WHERE signal_id=? AND state='new'",
        (decision, by, state, sig["signal_id"]),
    )


# ---- feedback (design 6.4) --------------------------------------------------------------------------


def signal(c, signal_id: int):
    rows = _db.rows(c, "SELECT * FROM signal WHERE signal_id=?", (int(signal_id),))
    return rows[0] if rows else None


def _bump(conn, person: str, scope: str, category: str, *, useful=0, not_for_me=0, shift=None) -> dict:
    now = _db.now_iso(conn)
    conn.execute(
        "INSERT INTO attention_weight (person, scope, category, useful, not_for_me, level_shift, updated_at)"
        " VALUES (?,?,?,0,0,0,?) ON CONFLICT (person, scope, category) DO NOTHING",
        (person, scope, category, now),
    )
    conn.execute(
        "UPDATE attention_weight SET useful=useful+?, not_for_me=not_for_me+?, updated_at=?"
        " WHERE person=? AND scope=? AND category=?",
        (useful, not_for_me, now, person, scope, category),
    )
    if shift is not None:
        conn.execute(
            "UPDATE attention_weight SET level_shift=MAX(-2, MIN(1, level_shift+?))"
            " WHERE person=? AND scope=?"
            " AND category=?",
            (int(shift), person, scope, category),
        )
    return weight(conn, person, scope, category)


def instruction_text(category: str) -> str:
    label = category.replace(":", " / ")
    mark = INSTRUCTION_MARK.format(cat=category)
    return f"Don't notify me about {label}; leave it out of pushes and summaries {mark}."


def propose_instruction(conn, person: str, scope: str, category: str, created_by: str) -> int | None:
    """The standing-instruction proposal of a feedback card, through A3's `instructions.propose`
    (task 0091 I1): status 'pending', source 'feedback', bound to A3's payload hash, approved only
    by A3's card ([Approve] [Edit] [No], owner + hash checked on every tap). An existing pending or
    active one for the category is reused; None when A3 refuses (cap, said no before)."""
    from agent_harbor.awareness import instructions as INS

    text = instruction_text(category)
    for r in conn.execute(
        "SELECT instruction_id, text FROM instruction WHERE person=? AND scope=? AND domain='attention'"
        " AND status IN ('pending','active')",
        (person, scope),
    ).fetchall():
        if r[1] == text:
            return int(r[0])
    try:
        iid, _note = INS.propose(
            conn, person, scope, domain="attention", text=text, source="feedback", created_by=created_by
        )
    except INS.InstructionError as e:
        log.info("attention instruction for %s not proposed: %s", category, e)
        return None
    return iid


@dataclass
class FeedbackResult:
    ok: bool
    text: str
    category: str = ""
    weight: dict | None = None
    shifted: bool = False
    instruction_id: int | None = None
    follow_up: bool = False  # show [Never this kind] [Brief is enough] [This was wrong]


def feedback(c, signal_id: int, verdict: str, *, person: str, actor: str) -> FeedbackResult:
    """One tap. verdict: useful | not_for_me | never | brief_enough | wrong. `person` is the one the
    tapping Telegram user maps to; a signal of another person is refused."""

    def run(conn) -> FeedbackResult:
        s = signal(conn, signal_id)
        if s is None or s["person"] != person:
            return FeedbackResult(False, "That message is not yours or is gone.")
        cat, scope = s["category"], s["scope"]
        if verdict == "useful":
            if s["feedback"] == "useful":
                return FeedbackResult(True, "Noted already.", cat)
            conn.execute("UPDATE signal SET feedback='useful' WHERE signal_id=?", (signal_id,))
            w = _bump(conn, person, scope, cat, useful=1)
            up = False
            if s["urgency"] == "week" and w["useful"] % USEFUL_SHIFT_AT == 0 and w["level_shift"] < 1:
                w = _bump(conn, person, scope, cat, shift=+1)
                up = True
            return FeedbackResult(
                True, "Thanks, noted." + (" I'll bring these up sooner." if up else ""), cat, w, up
            )
        if verdict == "not_for_me":
            if s["feedback"] == "not_for_me":
                return FeedbackResult(True, "Noted already.", cat, follow_up=True)
            conn.execute("UPDATE signal SET feedback='not_for_me' WHERE signal_id=?", (signal_id,))
            w = _bump(conn, person, scope, cat, not_for_me=1)
            if w["not_for_me"] % NOT_FOR_ME_SHIFT_AT == 0 and w["level_shift"] > -2:
                w = _bump(conn, person, scope, cat, shift=-1)
                iid = propose_instruction(conn, person, scope, cat, actor)
                return FeedbackResult(
                    True, "Second time for this kind: I'll keep them quieter.", cat, w, True, iid, True
                )
            return FeedbackResult(True, "Noted. What should I do with this kind?", cat, w, follow_up=True)
        if verdict == "never":
            iid = propose_instruction(conn, person, scope, cat, actor)
            if iid is None:
                return FeedbackResult(True, "I could not propose that instruction (see /instructions).", cat)
            return FeedbackResult(True, "Proposed instruction below.", cat, instruction_id=iid)
        if verdict == "brief_enough":
            w = _bump(conn, person, scope, cat, shift=-1)
            return FeedbackResult(True, "OK: this kind goes to the summary from now on.", cat, w, True)
        if verdict == "wrong":
            conn.execute("UPDATE signal SET feedback='wrong' WHERE signal_id=?", (signal_id,))
            return FeedbackResult(True, "What's wrong? Reply to this message.", cat)
        return FeedbackResult(False, "Unknown button.", cat)

    return _db.write(c, run)


def fold(c, person: str, scope: str, signal_ids: list[int]) -> int:
    """The summary that showed these signals went out: they are 'folded'."""
    if not signal_ids:
        return 0

    def run(conn) -> int:
        n = 0
        for sid in signal_ids:
            n += conn.execute(
                "UPDATE signal SET state='folded' WHERE signal_id=? AND person=? AND scope=? AND state='new'",
                (int(sid), person, scope),
            ).rowcount
        return n

    return _db.write(c, run)
