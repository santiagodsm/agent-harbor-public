"""Quiet system (task 0133, WP4; the design notes): one daily digest, a push only
for what needs the owner today.

Plain code, no model, no process (CLAUDE.md Rule 1). Switch `quiet_system` (awareness.json, missing
= on); it acts only while `summaries` is on too, because the today summary (07:30 weekdays, 08:30
weekends) is where the rerouted items land. Off: every path behaves exactly as before 0133.

What it does:
1. Incidents (agent_harbor.incidents.record_event calls `on_incident_event` inside its transaction):
   - `route()`: auto-fixed or in-repair events (restarted, fixed, recovered, repairing) and info
     alerts never post in the Selfheal topic; they become one digest line per service ("MediaApp:
     restarted 3 times; fine now"), computed at digest time from `incident_event` since the last
     digest (the design's dedupe key `incident:<service>:<day>`, done by grouping, so no column and
     no migration are needed).
   - Still broken after the fix ("could NOT fix"), critical alerts, offline: posted as before (the
     Selfheal message with its buttons) and counted against the daily push cap (a `signal` row with
     decision 'push', state 'sent', so `attention.push_counts` sees it). A non-critical one over the
     cap goes to the digest instead; a critical one is always posted (a broken service).
   - A quiet incident that later turns critical gets its Selfheal post then (notify_state 'post').
   - "Fixed: ..." follow-ups are dropped (good news waits for the digest; the summary message is
     still edited silently to ✅).
   - Quiet incidents get `pushover_at` set ('quiet: digest') so the Telegram-did-not-deliver
     Pushover fallback never fires for a message that was never meant to be sent.
2. Stale incidents (`fixed_candidates`): open or muted, nothing new for VERIFY_QUIET_S, and VERIFIED
   healthy now: the service's check is in the newest selfheal "OK:" line (selfheal runs every 20
   min; the line must be fresh), or a coordinator-side verifier (mail store: the mail watch ran
   cleanly after the incident). The digest lists them with one [Close fixed] button; /status counts
   them apart ("2 open, 6 look fixed").
3. The digest "System" section (`system_items`, called by summaries.gather for the today summary):
   incident lines, the fixed candidates, open ones that are not verified, then every registered
   system provider: WP3's calendar duplicates and WP9's family folder plug in here (see
   SYSTEM_PROVIDERS / register_system_provider and DIGEST_ACTIONS / register_digest_action).
4. Batched cards: profile proposals become one card (gateway/profile_command.py uses
   `profile_batch_*` here): [Approve all] [Review one by one] [Reject all].
5. Push cap: `push.max_per_day` default 12 -> 4 (settings registry and attention).
6. Mail watch every 10 min: `tick` reschedules each mail watch still at the old default `every 30m`
   once (an audit row marks it, so a later change by the owner is never undone).

Provider interface (WP3 calendar duplicates, WP9 family folder, anything later):
    fn(c, person, scope, now, tz) -> list[dict]
        c: sqlite3 connection or the Database; plain code, DB only (no model, no HTTP, no
        HomeData). Each item: {"ref": "<name>:<id>", "text": one line, "action": optional name of a
        registered digest action}. At most MAX_PROVIDER_ITEMS per provider; a ref without the
        provider's "<name>:" prefix or a multi-line text is dropped; a provider that raises costs
        only its own lines.
Action interface (one button on the digest, `an:x:<summary signal>:<action>`, handled by
gateway/attention_buttons.py):
    fn(db, person, scope, actor, now) -> str     the one-line result shown to the owner
    It must recompute what to act on at tap time (never trust the digest text) and act only on
    rows Harbor owns.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.quiet")

SWITCH = "quiet_system"
DEFAULT_SELFHEAL_DIR = SETTINGS.mini_home / "selfheal"
SELFHEAL_DIR: Path | None = None  # set by `tick` from the coordinator config; tests set it
HEALTH_FRESH_S = 2 * 3600  # selfheal runs every 20 min; an older OK line proves nothing
VERIFY_QUIET_S = 6 * 3600  # no new event for this long before "looks fixed" is offered
MAX_LINES = 8  # incident lines in the digest
MAX_PROVIDER_ITEMS = 10
DIGEST_WINDOW_S = 26 * 3600  # no summary sent yet: the last 26 h
CB_ACTION = "x"  # an:x:<signal>:<action>
MAIL_WATCH_OLD, MAIL_WATCH_NEW = "every 30m", "every 10m"
MAIL_MARK = "quiet.mail_watch_10m"

# selfheal service names -> selfheal check names (the "OK:" line), where they differ
CHECK_ALIASES = {"tcc_prompt": "harbor_tcc"}
LABELS = {
    "mediaapp": "MediaApp",
    "media": "Media",
    "openwebui": "Open WebUI",
    "ollama": "Ollama",
    "homeassistant": "Home Assistant",
    "runner": "the Actions runner",
    "memory": "Memory",
    "cpu": "CPU",
    "disks": "Disks",
    "space": "Disk space",
    "tcc_prompt": "Privacy prompt",
    "harbor_worker": "Shelly's worker",
    "harbor_coordinator": "the coordinator",
    "harbor_backup": "Agent Harbor backup",
    "harbor_cleanup": "Agent Harbor cleanup",
    "harbor_engine_mail": "Mail on the mini",
}
QUIET_KINDS = frozenset({"restarted", "fixed", "recovered", "repairing"})
KIND_WORDS = {  # digest wording per event kind, in this order; 'repairing' is never counted
    "unfixed": ("Claude could not fix it", "{n} times"),
    "offline": ("offline", "{n} times"),
    "alert": ("alert", "{n} alerts"),
    "stale": ("alert", "{n} alerts"),
    "restarted": ("restarted", "{n} times"),
    "fixed": ("fixed by Claude", "{n} times"),
    "recovered": ("recovered", "{n} times"),
}


def active(switches=None) -> bool:
    """`quiet_system` and `summaries` both on (the digest must exist before anything waits for it).
    Never raises: a switch problem means off (the old, louder behaviour)."""
    try:
        from agent_harbor.awareness import switches as SW

        sw = switches or SW.default()
        return bool(sw.enabled(SWITCH) and sw.enabled("summaries"))
    except Exception:  # noqa: BLE001
        return False


def owner(db) -> tuple[str, str, str, str]:
    """(caller, scope, owner, person) of the system's owner (the personal scope)."""
    from agent_harbor.awareness import attention as A
    from agent_harbor.engine import matters as M

    w = M.PERSONAL
    return w.caller, w.scope, w.owner, A.person_for(db, w.scope)


def label(service: str) -> str:
    s = str(service or "")
    if s.startswith("watchdog_"):
        inner = s[len("watchdog_") :]
        return f"Watchdog: {LABELS.get(inner, inner)}"
    return LABELS.get(s, s)


def check_for(service: str) -> str:
    """The selfheal check that proves `service` healthy (watchdog_<x> -> x, aliases, else itself)."""
    s = str(service or "")
    if s in CHECK_ALIASES:
        return CHECK_ALIASES[s]
    return s[len("watchdog_") :] if s.startswith("watchdog_") else s


def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo is not None else d.replace(tzinfo=UTC)


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_of(db) -> datetime:
    clock = getattr(db, "clock", None)
    return clock() if callable(clock) else datetime.now(UTC)


def _rows(c, sql: str, args: tuple = ()) -> list:
    """Rows from a sqlite3 connection or the Database; [] when a table is missing (old schema)."""
    try:
        if isinstance(c, sqlite3.Connection):
            return list(c.execute(sql, args).fetchall())
        return list(c.query(sql, args))
    except sqlite3.Error as e:
        log.info("quiet: query skipped (%s)", e)
        return []


# ==== selfheal health (the newest "OK:" line) =======================================================


@dataclass(frozen=True)
class Health:
    at: datetime  # when that selfheal run passed (UTC)
    ok: frozenset[str]  # the checks it listed as OK
    fresh: bool


_OK_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) OK: (.*)$")
_TAIL_CACHE: dict[str, tuple[tuple, str]] = {}
_TAIL_LOCK = threading.Lock()


def _tail(path: Path, limit: int = 64 * 1024) -> str:
    """The last `limit` bytes of a selfheal log (internal disk, never HomeData), cached by
    (mtime, size): /status and the digest read it without re-reading an unchanged file."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    sig = (st.st_mtime_ns, st.st_size)
    with _TAIL_LOCK:
        hit = _TAIL_CACHE.get(str(path))
        if hit is not None and hit[0] == sig:
            return hit[1]
    try:
        with open(path, "rb") as f:
            f.seek(max(0, st.st_size - limit))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    with _TAIL_LOCK:
        _TAIL_CACHE[str(path)] = (sig, text)
    return text


def selfheal_dir() -> Path:
    if SELFHEAL_DIR is not None:
        return Path(SELFHEAL_DIR)
    env = os.environ.get("HARBOR_SELFHEAL_DIR")
    return Path(env) if env else DEFAULT_SELFHEAL_DIR


def health(now: datetime, tz: str | None = None, sdir: Path | None = None) -> Health | None:
    """The newest selfheal "OK:" line of today's or yesterday's log (selfheal writes local time),
    or None when there is none. `fresh` = at most HEALTH_FRESH_S old."""
    from agent_harbor.engine.jobs import local_tz_name

    z = ZoneInfo(tz or local_tz_name())
    loc = now.astimezone(z)
    base = Path(sdir) if sdir is not None else selfheal_dir()
    for day in (loc.date(), loc.date() - timedelta(days=1)):
        text = _tail(base / "logs" / f"{day.isoformat()}.log")
        for line in reversed(text.splitlines()):
            m = _OK_RE.match(line.strip())
            if not m:
                continue
            try:
                at = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=z).astimezone(UTC)
            except ValueError:
                continue
            ok = frozenset(w for w in m.group(2).split() if w)
            return Health(at, ok, 0 <= (now - at).total_seconds() <= HEALTH_FRESH_S)
    return None


# ==== verification of stale incidents ==============================================================


def _verify_mail(c, inc, now: datetime) -> str | None:
    """harbor_engine_mail: the mail watch ran cleanly after the incident's last event."""
    last = _parse(inc["last_seen"])
    for j in _rows(
        c,
        "SELECT status, consecutive_failures, last_run_at, config FROM job WHERE kind='watch'"
        " AND status='active'",
    ):
        try:
            src = json.loads(j["config"] or "{}").get("source")
        except ValueError:
            src = None
        ran = _parse(j["last_run_at"])
        if src == "mail" and not j["consecutive_failures"] and ran is not None and last is not None:
            if ran > last + timedelta(hours=1):
                return "the mail watch has run cleanly since"
    return None


VERIFIERS = {"harbor_engine_mail": _verify_mail}  # service -> fn(c, inc, now) -> reason | None


def verified(c, inc, now: datetime, h: Health | None) -> str | None:
    """Why this open incident is fixed now, or None (not verified: it stays open)."""
    last = _parse(inc["last_seen"])
    if last is None or (now - last).total_seconds() < VERIFY_QUIET_S:
        return None
    fn = VERIFIERS.get(inc["service"])
    if fn is not None:
        try:
            return fn(c, inc, now)
        except Exception:  # noqa: BLE001 - a verifier bug means "not verified"
            log.exception("quiet: verifier for %s failed", inc["service"])
            return None
    if h is not None and h.fresh and h.at > last and check_for(inc["service"]) in h.ok:
        return "selfheal's checks pass"
    return None


def open_split(c, now: datetime, h: Health | None = None, tz: str | None = None) -> tuple[list, list]:
    """(verified fixed: [(incident, reason)], still open: [incident]) of every open/muted incident."""
    if h is None:
        try:
            h = health(now, tz)
        except Exception:  # noqa: BLE001
            h = None
    fixed, other = [], []
    for inc in _rows(c, "SELECT * FROM incident WHERE status IN ('open','muted') ORDER BY incident_id"):
        why = verified(c, inc, now, h)
        (fixed.append((inc, why)) if why else other.append(inc))
    return fixed, other


def fixed_candidates(c, now: datetime, tz: str | None = None) -> list:
    return open_split(c, now, tz=tz)[0]


def close_fixed(db, person: str, scope: str, actor: str, now: datetime | None = None) -> str:
    """Digest action: resolve every incident verified fixed NOW (recomputed at tap time)."""
    from agent_harbor import incidents

    now = now or _now_of(db)
    done = []
    for inc, why in fixed_candidates(db, now):
        if incidents.resolve(db, int(inc["incident_id"]), actor, reason=f"verified fixed: {why}"):
            done.append(f"#{inc['incident_id']} {label(inc['service'])}")
    if not done:
        return "Nothing to close: none is verified fixed right now."
    return f"Closed {len(done)}: " + ", ".join(done)


def status_line(db, now: datetime | None = None) -> str:
    """The /status Selfheal line: open incidents split into still open and verified fixed."""
    now = now or _now_of(db)
    fixed, other = open_split(db, now)
    muted = sum(1 for r in other if r["status"] == "muted")
    if not fixed and not other:
        return "Selfheal: no open incidents ✅"
    parts = []
    if other:
        m = f" ({muted} muted)" if muted else ""
        parts.append(f"{len(other)} open{m}, see /selfheal")
    if fixed:
        parts.append(f"{len(fixed)} look fixed (closing offered in the morning digest)")
    if not other:
        return "Selfheal: no open problems ✅; " + parts[0]
    return "Selfheal: " + "; ".join(parts)


# ==== incidents: routing at ingest =================================================================


def route(kind: str, severity: str) -> str:
    """'now' (post + push) or 'digest'."""
    if kind == "unfixed":
        return "now"
    if kind in QUIET_KINDS:
        return "digest"
    if kind == "offline":
        return "now" if severity in ("critical", "warning") else "digest"
    return "now" if severity == "critical" else "digest"  # alert, stale, anything else


def count_push(c, db, person: str, scope: str, caller: str, owner_: str, ref: str, title: str) -> None:
    """Record a push that went out on another path (a Selfheal post) so the daily cap sees it."""
    now = db.now() if hasattr(db, "now") else _iso(datetime.now(UTC))
    c.execute(
        "INSERT INTO signal (caller, scope, owner, person, source, category, ref, title, why, urgency,"
        " due_at, dedupe_key, created_at, decision, decided_by, state, sent_at)"
        " VALUES (?,?,?,?,'alert','system:incident',?,?,'','now',NULL,?,?,'push','quiet:incident','sent',?)"
        " ON CONFLICT (person, dedupe_key) DO NOTHING",
        (
            caller,
            scope,
            owner_,
            person,
            ref[:200],
            title.strip()[:300] or "Incident",
            f"push:{ref}"[:200],
            now,
            now,
        ),
    )


def _cap_full(c, db, person: str, scope: str, now: datetime) -> bool:
    from agent_harbor.awareness import attention as A

    tz = A.tz_for(c, person, scope, None)
    _, day = A.push_counts(c, person, now, tz)
    _, max_day = A._caps(c, person, scope)
    return day >= max_day


def on_incident_event(
    db, c, iid: int, ev, created: bool, prev_followup: str | None = None, prev_critical: int = 0
) -> str | None:
    """Called by incidents.record_event inside its transaction, after the row is written. Returns
    'now' | 'digest' | None (switch off). `prev_followup`/`prev_critical`: the incident's pending
    follow-up before this event. Never raises (the caller also guards)."""
    if not active():
        return None
    inc = c.execute("SELECT * FROM incident WHERE incident_id=?", (iid,)).fetchone()
    if inc is None:
        return None
    caller, scope, owner_, person = owner(db)
    now = _now_of(db)
    urg = route(ev.kind, ev.severity)
    if urg == "now" and ev.severity != "critical" and _cap_full(c, db, person, scope, now):
        urg = "digest"  # the cap: a non-critical one waits for the digest
    posted = inc["outbound_id"] is not None
    if urg == "now":
        if not posted and inc["notify_state"] != "post" and inc["status"] != "resolved":
            # a quiet incident that turned bad: post it now (current text; no separate follow-up)
            c.execute(
                "UPDATE incident SET notify_state='post', pushover_at=NULL, pushover_result=NULL,"
                " followup=NULL, followup_critical=0 WHERE incident_id=?",
                (iid,),
            )
            count_push(c, db, person, scope, caller, owner_, f"incident:{iid}:{ev.key}", ev.title)
        elif not posted and created:  # a new incident: its first post (a pending one counted already)
            count_push(c, db, person, scope, caller, owner_, f"incident:{iid}:{ev.key}", ev.title)
        elif posted and inc["followup"] and inc["followup"] != prev_followup:
            count_push(c, db, person, scope, caller, owner_, f"incident:{iid}:{ev.key}", ev.title)
        return "now"
    # digest: never a new Telegram message for this event. Not posted yet: a new incident, or a
    # quiet one (record_event turned its 'none' into 'edit'); one already waiting for its post
    # (an earlier 'now' event, notify_state 'post') keeps it.
    if not posted and (created or inc["notify_state"] != "post"):
        c.execute(
            "UPDATE incident SET notify_state='none', followup=NULL, followup_critical=0,"
            " pushover_at=COALESCE(pushover_at, ?), pushover_result=COALESCE(pushover_result,"
            " 'quiet: digest') WHERE incident_id=?",
            (db.now(), iid),
        )
    elif inc["followup"] != prev_followup:
        # posted earlier: the summary message is still edited silently (✅, counter); this event's
        # follow-up ("Fixed: ...", a non-critical "Worse now") is dropped, earlier pending ones stay
        c.execute(
            "UPDATE incident SET followup=?, followup_critical=? WHERE incident_id=?",
            (prev_followup or None, int(bool(prev_followup) and bool(prev_critical)), iid),
        )
    return "digest"


# ==== the digest's System section ==================================================================


def _since(c, person: str, now: datetime) -> datetime:
    rows = _rows(
        c,
        "SELECT MAX(sent_at) AS s FROM signal WHERE person=? AND category='summary:today' AND state='sent'",
        (person,),
    )
    last = _parse(rows[0]["s"]) if rows and rows[0]["s"] else None
    floor = now - timedelta(seconds=DIGEST_WINDOW_S)
    return last if last is not None and last > floor else floor


def incident_lines(c, now: datetime, since: datetime, h: Health | None) -> list[dict]:
    """One line per service for the events since the last digest (the dedupe-per-service-per-day
    rule, done by grouping)."""
    rows = _rows(
        c,
        "SELECT i.service AS service, e.kind AS kind, COUNT(*) AS n, MAX(e.received_at) AS last"
        " FROM incident_event e JOIN incident i ON i.incident_id = e.incident_id"
        " WHERE e.received_at >= ? GROUP BY i.service, e.kind",
        (_iso(since),),
    )
    by: dict[str, dict[str, int]] = {}
    last: dict[str, str] = {}
    for r in rows:
        by.setdefault(r["service"], {})[r["kind"]] = int(r["n"])
        last[r["service"]] = max(last.get(r["service"], ""), str(r["last"] or ""))
    out = []
    for service in sorted(by, key=lambda s: last.get(s, ""), reverse=True):
        kinds = by[service]
        parts = []
        for kind, (word, fmt) in KIND_WORDS.items():
            n = kinds.get(kind, 0)
            if not n:
                continue
            if kind in ("alert", "stale"):
                parts.append("1 alert" if n == 1 else fmt.format(n=n))
            else:
                parts.append(word if n == 1 else f"{word} {fmt.format(n=n)}")
        if not parts:  # only 'repairing' events: a repair is under way
            parts.append("repair started")
        out.append(
            {
                "ref": f"incidents:{service}",
                "section": "system",
                "text": f"{label(service)}: {', '.join(parts)}; {_state_of(c, service, now, h)}",
            }
        )
    if len(out) > MAX_LINES:
        rest = len(out) - (MAX_LINES - 1)
        out = out[: MAX_LINES - 1] + [
            {
                "ref": "incidents:more",
                "section": "system",
                "text": f"{rest} more services had events (/selfheal)",
            }
        ]
    return out


def _state_of(c, service: str, now: datetime, h: Health | None) -> str:
    open_ = _rows(
        c,
        "SELECT * FROM incident WHERE service=? AND status IN ('open','muted')"
        " ORDER BY incident_id DESC LIMIT 1",
        (service,),
    )
    if open_:
        inc = open_[0]
        if verified(c, inc, now, h):
            return "fine now"
        if (
            h is not None
            and h.fresh
            and h.at > (_parse(inc["last_seen"]) or now)
            and check_for(service) in h.ok
        ):
            return "fine now (selfheal checks pass)"
        return f"still open (#{inc['incident_id']})"
    return "fine now"


# WP3 / WP9 plug in here (integration adds one line each, or calls register_system_provider):
#   "calendar_dupes": ("agent_harbor.<wp3 module>", "<fn>", "<switch>")   duplicates + [Merge]
#   "family_folder":  ("agent_harbor.<wp9 module>", "<fn>", "family_folder")
SYSTEM_PROVIDERS: dict[str, tuple[str, str, str | None]] = {
    # task 0140 (WP9) at integration 0138: local-folder problems and writes waiting for a writer
    "family_folder": ("agent_harbor.family_folder", "system_items", "family_folder"),
    # task 0141: what Shelly closed by herself (past items)
    "tidy": ("agent_harbor.tidy", "system_items", "self_tidy"),
}
_RUNTIME_PROVIDERS: dict[str, object] = {}
# action name -> (button label, module, function); runtime ones hold the function itself
DIGEST_ACTIONS: dict[str, tuple[str, str, str]] = {
    "close_fixed": ("Close fixed incidents", "agent_harbor.quiet", "close_fixed"),
}
_RUNTIME_ACTIONS: dict[str, tuple[str, object]] = {}
_ACTION_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")


def register_system_provider(name: str, fn) -> None:
    """Add a System-section provider at runtime (tests, or a package at import)."""
    _RUNTIME_PROVIDERS[name] = fn


def register_digest_action(name: str, button: str, fn) -> None:
    if not _ACTION_RE.fullmatch(name):
        raise ValueError("action name: lowercase letters, digits, _ (max 24)")
    _RUNTIME_ACTIONS[name] = (button, fn)


# task 0141: actions with an argument, `<prefix>_<arg>` (e.g. undom_12 = undo merge 12): the label
# and the function get the argument. Registered at runtime by the owning package.
_PREFIX_ACTIONS: dict[str, tuple[object, object]] = {}


def register_digest_action_prefix(prefix: str, label_fn, fn) -> None:
    """label_fn(arg) -> button text or None (unknown arg); fn(db, person, scope, actor, now, arg)."""
    if not re.fullmatch(r"[a-z][a-z0-9]{0,9}", prefix):
        raise ValueError("prefix: lowercase letters and digits (max 10)")
    _PREFIX_ACTIONS[prefix] = (label_fn, fn)


def _prefixed(name: str):
    head, sep, arg = str(name or "").partition("_")
    if sep and head in _PREFIX_ACTIONS and re.fullmatch(r"[0-9]{1,12}", arg):
        return _PREFIX_ACTIONS[head], arg
    return None, None


def action_label(name: str) -> str | None:
    if name in _RUNTIME_ACTIONS:
        return _RUNTIME_ACTIONS[name][0]
    pa, arg = _prefixed(name)
    if pa is not None:
        try:
            lab = pa[0](arg)
        except Exception:  # noqa: BLE001
            log.exception("digest action label %s failed", name)
            return None
        return str(lab)[:40] if lab else None
    a = DIGEST_ACTIONS.get(name)
    return a[0] if a else None


def _action_fn(name: str):
    if name in _RUNTIME_ACTIONS:
        return _RUNTIME_ACTIONS[name][1]
    pa, arg = _prefixed(name)
    if pa is not None:
        fn = pa[1]
        return lambda db, person, scope, actor, now: fn(db, person, scope, actor, now, arg)
    a = DIGEST_ACTIONS.get(name)
    if a is None:
        return None
    return getattr(importlib.import_module(a[1]), a[2], None)


def run_action(db, name: str, person: str, scope: str, actor: str, now: datetime | None = None) -> str:
    """A digest button tap. Never raises."""
    fn = _action_fn(name) if _ACTION_RE.fullmatch(str(name or "")) else None
    if fn is None:
        return "Unknown button."
    try:
        text = str(fn(db, person, scope, actor, now or _now_of(db)) or "Done.")
    except Exception:  # noqa: BLE001
        log.exception("digest action %s failed", name)
        return "That did not work; nothing was changed by the failed step."
    try:
        db.audit(actor, "quiet.digest_action", "ok", entity=f"action:{name}", metadata={"result": text[:200]})
    except Exception:  # noqa: BLE001
        log.exception("digest action audit failed")
    return text


def provider_items(c, person: str, scope: str, now: datetime, tz: str, switches=None) -> list[dict]:
    from agent_harbor.awareness import switches as SW

    sw = switches or SW.default()
    fns: list[tuple[str, object]] = []
    for name, (mod, func, switch) in SYSTEM_PROVIDERS.items():
        try:
            if switch and not sw.enabled(switch):
                continue
            fn = getattr(importlib.import_module(mod), func, None)
        except Exception:  # noqa: BLE001
            log.exception("system provider %s could not load", name)
            continue
        if callable(fn):
            fns.append((name, fn))
    fns += list(_RUNTIME_PROVIDERS.items())
    out = []
    for name, fn in fns:
        try:
            got = fn(c, person, scope, now, tz) or []
        except Exception:  # noqa: BLE001
            log.exception("system provider %s failed", name)
            continue
        n = 0
        for it in got:
            if n >= MAX_PROVIDER_ITEMS:
                break
            if not isinstance(it, dict):
                continue
            ref, text = it.get("ref"), it.get("text")
            if not isinstance(ref, str) or not ref.startswith(name + ":") or not isinstance(text, str):
                continue
            text = text.strip()
            if not text or "\n" in text:
                continue
            item = {"ref": ref[:200], "section": "system", "text": text[:200]}
            act = it.get("action")
            if isinstance(act, str) and action_label(act) is not None:
                item["action"] = act
            out.append(item)
            n += 1
    return out


def system_items(c, person: str, scope: str, kind: str, now: datetime, tz: str) -> list[dict]:
    """The today summary's System section (summaries.gather). [] when off or for the week."""
    if kind != "today" or not active():
        return []
    items: list[dict] = []
    try:
        h = health(now)
    except Exception:  # noqa: BLE001
        h = None
    try:
        items += incident_lines(c, now, _since(c, person, now), h)
        fixed, other = open_split(c, now, h)
        if fixed:
            names = ", ".join(f"#{i['incident_id']} {label(i['service'])}" for i, _ in fixed[:6])
            more = f" and {len(fixed) - 6} more" if len(fixed) > 6 else ""
            items.append(
                {
                    "ref": "incidents:fixed",
                    "section": "system",
                    "text": f"{len(fixed)} old incidents look fixed now ({names}{more}); "
                    "close them with the button",
                    "action": "close_fixed",
                }
            )
        stale = [
            i for i in other if (now - (_parse(i["last_seen"]) or now)).total_seconds() >= VERIFY_QUIET_S
        ]
        if stale and not _tidy_on():
            names = ", ".join(f"#{i['incident_id']} {label(i['service'])}" for i in stale[:5])
            items.append(
                {
                    "ref": "incidents:unverified",
                    "section": "system",
                    "text": f"Still open, not verified fixed: {names} (see /selfheal)",
                }
            )
        elif stale:
            # task 0141: open incidents are Shelly's job (tidy.py asks her to fix each one once). The
            # digest says only what truly needs him: her fix ran and the incident is still open.
            # a broken service (critical) is never handed to Shelly: say it is still open, as a report
            crit = [i for i in stale if i["severity"] == "critical"]
            if crit:
                names = ", ".join(f"#{i['incident_id']} {label(i['service'])}" for i in crit[:3])
                items.append(
                    {"ref": "incidents:critical", "section": "system", "text": f"Still broken: {names}"}
                )
            stuck = [i for i in stale if i["severity"] != "critical" and _fix_finished(c, i)]
            if stuck:
                names = ", ".join(f"#{i['incident_id']} {label(i['service'])}" for i in stuck[:3])
                items.append(
                    {
                        "ref": "incidents:needs_you",
                        "section": "system",
                        "text": f"Needs your decision: {names} "
                        "(Shelly could not fix it; details in /selfheal)",
                    }
                )
    except Exception:  # noqa: BLE001 - the System section never costs the summary
        log.exception("quiet: incident section failed")
    items += provider_items(c, person, scope, now, tz)
    return items


def _tidy_on() -> bool:
    from agent_harbor.awareness import switches as SW

    try:
        return SW.enabled("self_tidy")
    except Exception:  # noqa: BLE001
        return True


def _fix_finished(c, inc) -> bool:
    """Shelly's fix task for this incident ran to the end (and the incident is still open)."""
    tid = inc["fix_task_id"] if "fix_task_id" in inc.keys() else None
    if tid is None:
        return False
    rows = _rows(c, "SELECT status FROM task WHERE task_id=?", (int(tid),))
    return bool(rows) and rows[0]["status"] in ("completed", "failed", "cancelled")


def actions_of(items: list[dict]) -> list[str]:
    seen: list[str] = []
    for it in items:
        a = it.get("action")
        if isinstance(a, str) and a not in seen and action_label(a) is not None:
            seen.append(a)
    return seen[:3]


def action_rows(signal_id: int, actions: list[str]) -> list[list[dict]]:
    from agent_harbor.awareness import attention as A

    rows = []
    for a in actions or []:
        lab = action_label(a)
        if lab:
            rows.append([{"text": lab, "callback_data": f"{A.CB}{CB_ACTION}:{int(signal_id)}:{a}"[:64]}])
    return rows


# ==== the coordinator hook ===========================================================================


def tick(co, now) -> None:
    """Hook (every 300 s, switch `quiet_system`): remember selfheal's directory and move the mail
    watch from every 30 min to every 10 min once per job."""
    global SELFHEAL_DIR
    sd = getattr(getattr(co, "cfg", None), "selfheal_dir", None)
    if sd:
        SELFHEAL_DIR = Path(sd)
    if not active():
        return
    mail_watch_10m(co.db)


def mail_watch_10m(db) -> list[int]:
    """Each mail watch job still at `every 30m` -> `every 10m`, once (an audit row marks the job, so
    a later schedule the owner sets is never changed back). Returns the job ids changed."""
    from agent_harbor.engine.matters import Matters

    changed = []
    for j in db.query(
        "SELECT job_id, config FROM job WHERE kind='watch' AND status IN ('active','paused','failing')"
        " AND schedule=?",
        (MAIL_WATCH_OLD,),
    ):
        try:
            src = json.loads(j["config"] or "{}").get("source")
        except ValueError:
            continue
        if src != "mail":
            continue
        ent = f"job:{j['job_id']}"
        if db.one("SELECT 1 FROM audit_event WHERE operation=? AND entity=?", (MAIL_MARK, ent)):
            continue
        try:
            Matters(db).job_reschedule(
                int(j["job_id"]), MAIL_WATCH_NEW, actor="coordinator", origin="quiet_system"
            )
        except Exception:  # noqa: BLE001
            log.exception("quiet: mail watch %s not rescheduled", j["job_id"])
            continue
        db.audit("coordinator", MAIL_MARK, "ok", entity=ent, metadata={"schedule": MAIL_WATCH_NEW})
        changed.append(int(j["job_id"]))
    return changed


# ==== batched profile cards ==========================================================================

PF_BATCH = "pf:b:"  # pf:b:<A|R|L>:<max proposal id>:<hash10>
_PF_RE = re.compile(r"pf:b:([ARL]):([0-9]{1,9}):([0-9a-f]{10})")
BATCH_MIN = 2  # one pending proposal keeps its own card


def profile_batch_hash(rows) -> str:
    import hashlib

    body = "|".join(f"{r['proposal_id']}:{r['payload_sha256']}" for r in rows)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:10]


def profile_batch_text(rows) -> str:
    from agent_harbor import profile as PF

    lines = [f"{len(rows)} proposed profile changes (nothing changes until you approve):"]
    for r in rows[:20]:
        what = r["text"] if r["op"] != "remove" else r["old_text"]
        verb = {"add": "add", "remove": "remove", "replace": "replace"}.get(r["op"], r["op"])
        sec = PF.LABEL.get(r["section"], r["section"])
        lines.append(f"#{r['proposal_id']} {sec}, {verb}: " + " ".join(str(what or "").split())[:140])
    if len(rows) > 20:
        lines.append(f"... and {len(rows) - 20} more (Review shows them all).")
    return "\n".join(lines)


def profile_batch_markup(rows) -> dict:
    top = max(int(r["proposal_id"]) for r in rows)
    h = profile_batch_hash(rows)
    return {
        "inline_keyboard": [
            [
                {"text": "Approve all", "callback_data": f"{PF_BATCH}A:{top}:{h}"},
                {"text": "Reject all", "callback_data": f"{PF_BATCH}R:{top}:{h}"},
            ],
            [{"text": "Review one by one", "callback_data": f"{PF_BATCH}L:{top}:{h}"}],
        ]
    }


def parse_profile_batch(data: str | None) -> tuple[str, int, str] | None:
    m = _PF_RE.fullmatch(data or "")
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def batch_rows(pending, top: int) -> list:
    return [r for r in pending if int(r["proposal_id"]) <= int(top)]
