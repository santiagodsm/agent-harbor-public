"""Calendar watcher, reminders observer and calendar understanding (the design notes,
6.7; task 0084 A8 on the P1 contract of 0077).

Three engine jobs per scope, created once by `python -m agent_harbor.awareness.calendar_admin
create-jobs` (never by a model; nothing runs until they exist):

    source              kind   cadence (decided by the hook, not the scheduler)    switch
    calendar            watch  every 15 min 07:00-22:00 local, hourly at night      calendar_watch
    reminders           watch  every 30 min                                         reminders_watch
    calendar_classify   run    once a day (first hook tick after local midnight)    calendar_watch

The jobs carry `next_run_at = NULL`, so the engine scheduler never fires them; the P1 hooks
(`calendar_watch_tick`, `reminders_watch_tick`, every 300 s from Coordinator.maintenance) insert
the job_run for the current slot and ENQUEUE one engine task (capability engine_email, the mini
worker). CLAUDE.md Rule 1: nothing here reads EventKit, starts a process or runs a model. The
worker step is `agent_harbor.worker.engine_calendar` (harbor-mac through worker/mac_read.py, the
Sonnet batch in restricted mode).

Coordinator side, plain code:
- `calendar_lease`: the lease's `engine` field (from the tables, never from model text).
- `record`: the worker's report. A failed read (harbor-mac timeout, not authorized) produces no
  signal and does not move the cursor; an incident is recorded only once the watcher has had no
  good run for 2 hours. The first good run of each watcher is a silent baseline: the snapshot is
  written, nothing is submitted. Later runs diff against the snapshot (added, moved, cancelled,
  overlaps today/tomorrow) and add the 6.7 notices (period within 14 days, work during a
  vacation, a meeting during a flight, tight gaps between events in two places, prep). Every
  notice is a signal through `attention.submit` (A7 decides delivery; nothing is sent here).
  Reminders never submit an urgency that can push (`now`), and never a `due_at`.
- Snapshots: `<data dir>/awareness/<source>-<job>-<run>.json` (internal disk, 0600, dir 0700);
  `watch_cursor.snapshot_path` points to the current one; `page_hash` is its sha256.
- Classes and periods: code rules first (`classify_rule`), one Sonnet batch a day for the rest
  (worker side), rows in `calendar_class` / `calendar_period`. A row he answered
  (`verdict_by = owner`) is never overwritten by code or model.
- Routine candidates go to memory through A1's `memory.add_fact(..., trust="observed")` as
  `pending` (task 0091 I1): the titles are T3, so they become active memory only after his tap
  (/memory pending), like A1's own calendar backfill.

Calendar titles, locations and notes are T3 (someone else may have written the invite): they
are cut to one short line in signal titles, never become instructions, and are fenced in the
model prompt (worker side). Notes never leave the worker: it reports only prep hints.

Preview kinds owned here: `calendar_scan`, `reminders_scan` (worker side, no DB writes).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_harbor.awareness import attention as AT

log = logging.getLogger("agent_harbor.awareness.calendar")

CATEGORIES = (
    "vacation",
    "travel",
    "work",
    "family",
    "kids_school",
    "appointment",
    "birthday",
    "holiday",
    "other",
)  # = migration 0032 calendar_class.category / calendar_period.kind

AVAILABLE_OPS: frozenset[str] = frozenset()
ARGS: dict = {}
PREVIEW_KINDS: frozenset[str] = frozenset({"calendar_scan", "reminders_scan"})

SRC_CAL, SRC_REM, SRC_CLS = "calendar", "reminders", "calendar_classify"
SOURCES = (SRC_CAL, SRC_REM, SRC_CLS)
SWITCH = {SRC_CAL: "calendar_watch", SRC_CLS: "calendar_watch", SRC_REM: "reminders_watch"}
TITLES = {
    SRC_CAL: "Calendar watch (all calendars)",
    SRC_REM: "Reminders observer (all lists)",
    SRC_CLS: "Calendar understanding (daily)",
}
SCHEDULE_TEXT = {SRC_CAL: "every 15m", SRC_REM: "every 30m", SRC_CLS: "every 1d"}  # display only
DAY_START, DAY_END = 7, 22  # 07:00-22:00 local: every 15 min; otherwise hourly
WINDOW_DAYS = 14  # design 6.1: the watch reads now .. +14 d
CLASSIFY_BACK, CLASSIFY_AHEAD = 30, 365  # design 6.7: 30 days back .. 365 ahead
NOTICE_DAYS = 14  # design 6.7: a period starting within 14 days
TIGHT_GAP_MIN = 30  # back-to-back events in two places: gap at most 30 min (no ETA in v1)
INCIDENT_AFTER_S = 2 * 3600  # no good run for 2 h -> one incident
MAX_MODEL_ITEMS = 150  # events per Sonnet session (a batch size: every event is classified, task 0143b)
MODEL_TIMEOUT_S = 300
KNOWN_IN_LEASE = 6000
# review round 1 (finding 10): a read that looks wrong re-baselines silently instead of flooding
FLOOD_MAX_CHANGES = 15  # more changes than this in one diff
FLOOD_SHARE = 0.30  # or more than this share of the events (and at least FLOOD_MIN_SHARE_N changes)
FLOOD_MIN_SHARE_N = 8  # a small calendar's few real changes are never a flood
STALE_SNAPSHOT_S = 24 * 3600  # the snapshot compared against is older than this
MAX_ROUTINES = 20
OPEN_TASK_STATES = ("queued", "assigned", "running", "reconciling", "waiting_for_approval", "blocked")


# ---- small helpers -------------------------------------------------------------------------------


def _zone(tz: str | None) -> ZoneInfo | None:
    try:
        return ZoneInfo(tz) if tz else None
    except (ValueError, KeyError):
        return None


def local(dt: datetime, tz: str | None) -> datetime:
    z = _zone(tz)
    return dt.astimezone(z) if z else dt.astimezone()


def parse_dt(s) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def occ_start(start) -> str:
    """An occurrence's start as the key part: UTC ISO (review round 1, finding 20: the same moment
    read with another offset is the same occurrence). Unparseable: the raw text."""
    d = parse_dt(start)
    return iso_utc(d) if d is not None else str(start or "")


def ev_key(ev: dict) -> str:
    """One occurrence: EventKit eventIdentifier + its UTC start (a recurring event shares the id).
    The same key everywhere: snapshots, calendar_class rows (occurrence_start) and period refs."""
    return f"{ev.get('id') or ''}|{occ_start(ev.get('start'))}"


def content_sha(ev: dict) -> str:
    """What the class depends on: unchanged hash = no new model run."""
    raw = "\x1f".join(
        str(ev.get(k) or "") for k in ("title", "start", "end", "all_day", "location", "calendar_id")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sha(*parts) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:32]


_CTRL = re.compile(r"[\x00-\x1f\x7f  ]+")


def t3(text, n: int = 80) -> str:
    """Calendar or reminder text (T3) as one short line for a signal title: no control
    characters, no newlines, no quotes that could look like Shelly's own words."""
    s = _CTRL.sub(" ", str(text or "")).replace('"', "'").replace("`", "'")
    s = re.sub(r"\s+", " ", s).strip()
    return (s[: n - 1] + "…") if len(s) > n else s


def span_dates(ev: dict, tz: str | None) -> tuple[date, date] | None:
    """(first day, last day) of an event, inclusive, in local time."""
    s, e = parse_dt(ev.get("start")), parse_dt(ev.get("end"))
    if s is None:
        return None
    e = e or s
    sd = local(s, tz).date()
    if ev.get("all_day"):
        # EventKit ends an all-day event at the next midnight (or 23:59:59 of the last day)
        ed = local(e - timedelta(seconds=1), tz).date() if e > s else sd
    else:
        ed = local(e, tz).date()
    return sd, max(sd, ed)


def is_multi_day(ev: dict, tz: str | None) -> bool:
    sp = span_dates(ev, tz)
    return bool(sp and ev.get("all_day") and (sp[1] - sp[0]).days >= 1)


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def fmt_day(d: date) -> str:
    return f"{_MONTHS[d.month - 1]} {d.day}"


def fmt_range(a: date, b: date) -> str:
    if a == b:
        return fmt_day(a)
    if (a.year, a.month) == (b.year, b.month):
        return f"{_MONTHS[a.month - 1]} {a.day}-{b.day}"
    return f"{fmt_day(a)} - {fmt_day(b)}"


def ordinal(n: int) -> str:
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def fmt_when(ev: dict, tz: str | None) -> str:
    s = parse_dt(ev.get("start"))
    if s is None:
        return "?"
    ls = local(s, tz)
    if ev.get("all_day"):
        sp = span_dates(ev, tz)
        return fmt_range(*sp) if sp else fmt_day(ls.date())
    return f"{fmt_day(ls.date())} {ls:%H:%M}"


# ---- classification: code rules (design 6.7 "code first") ----------------------------------------

# data map categories (migration 0030) -> calendar classes
MAP_CATEGORY = {
    "work": "work",
    "family": "family",
    "kids_school": "kids_school",
    "travel": "travel",
    "health": "appointment",
    "appointments": "appointment",
    "birthdays": "birthday",
    "holidays": "holiday",
}
_FLIGHT = re.compile(r"\b(flight|vuelo|fly(ing)? to|vuelo a)\b", re.I)
# IATA codes of airlines; case-sensitive on purpose
_AIRLINE = re.compile(r"\b(AM|AA|UA|DL|Y4|VB|WN|AS|B6|IB|AF|KL|LH|BA|CM|AV|AC|NK|F9|4O)\s?\d{2,4}\b")
_VACATION = re.compile(
    r"\b(vacation|vacations|vacaciones|vacas|pto|ooo|out of office|fuera de la oficina|day off|"
    r"d[ií]a libre|trip|viaje)\b",
    re.I,
)
_BIRTHDAY = re.compile(r"\b(birthday|bday|cumplea[nñ]os|cumple)\b", re.I)
_APPOINTMENT = re.compile(
    r"\b(doctor|dr|dra|dentist|dentista|m[eé]dico|pediatra|cita|appointment|consulta|"
    r"laboratorio|terapia|therapy|oftalm\w*|ortodoncista|taller|car service|verificaci[oó]n|"
    r"haircut|corte de pelo)\b",
    re.I,
)
_SCHOOL = re.compile(
    r"\b(school|escuela|colegio|kinder|k[ií]nder|preescolar|junta de padres|parents'? meeting|"
    r"field trip|excursi[oó]n|festival escolar|recital)\b",
    re.I,
)
_WORK = re.compile(
    r"(\b1:1\b|\b1-1\b|\bone on one\b|\bstand-?up\b|\bsync\b|\bsprint\b|\ball[- ]hands\b|"
    r"\btown ?hall\b|\bqbr\b|\bsteerco\b|\boffsite\b|\breview\b|\bretro\b|\bkick-?off\b|"
    r"\bworkshop\b|\binterview\b|\bentrevista\b|\breuni[oó]n\b|\bmeeting\b)",
    re.I,
)
_CAL_RULES = (
    (re.compile(r"birthday|cumplea", re.I), "birthday", 0.95),
    (re.compile(r"holiday|festivo|feriado", re.I), "holiday", 0.9),
    (re.compile(r"school|escuela|colegio", re.I), "kids_school", 0.8),
    (re.compile(r"\b(work|trabajo|office|oficina)\b", re.I), "work", 0.8),
)
_WORK_SOURCES = re.compile(r"exchange|outlook|office ?365|microsoft", re.I)


def is_flight(ev: dict) -> bool:
    title = str(ev.get("title") or "")
    if ev.get("all_day"):
        return False
    return bool(_FLIGHT.search(title) or _AIRLINE.search(title))


def classify_rule(ev: dict, cal_info: dict | None = None, tz: str | None = None) -> tuple[str, float] | None:
    """Code first (design 6.7): (category, confidence) or None = for the model.
    `cal_info`: calendar_id -> {"title", "source", "category"} (category from the data map)."""
    title = str(ev.get("title") or "")
    info = (cal_info or {}).get(str(ev.get("calendar_id") or "")) or {}
    if is_flight(ev):
        return "travel", 0.9
    if is_multi_day(ev, tz) and _VACATION.search(title):
        return "vacation", 0.95
    if _BIRTHDAY.search(title):
        return "birthday", 0.9
    mapped = MAP_CATEGORY.get(str(info.get("category") or ""))
    if mapped:
        return mapped, 0.9
    cal_title = str(info.get("title") or ev.get("calendar") or "")
    for rx, cat, conf in _CAL_RULES:
        if rx.search(cal_title):
            return cat, conf
    if _WORK_SOURCES.search(str(info.get("source") or "")):
        return "work", 0.85
    if _SCHOOL.search(title):
        return "kids_school", 0.75
    if _APPOINTMENT.search(title):
        return "appointment", 0.8
    if not ev.get("all_day") and _WORK.search(title):
        return "work", 0.7
    if ev.get("all_day") and _VACATION.search(title):
        return "vacation", 0.8  # a single day off
    return None


# ---- periods (design 6.7 "consecutive related events become one period") -------------------------

_DEST = re.compile(r"\b(?:to|a|hacia)\s+([A-Za-zÁÉÍÓÚÑáéíóúñü][A-Za-zÁÉÍÓÚÑáéíóúñü .'-]{1,40})", re.I)
_AFTER_VAC = re.compile(
    r"\b(?:vacation|vacations|vacaciones|vacas|trip|viaje)\b\s*(?:en|in|a|to)?\s*(.+)$", re.I
)


def _place(text: str) -> str:
    s = re.sub(r"[^A-Za-zÁÉÍÓÚÑáéíóúñü .'-]", " ", text or "")
    s = re.sub(r"\s+", " ", s).strip(" .-'")
    # drop a trailing flight code or filler words
    s = re.sub(r"\b(AM|AA|UA|DL|VB|WN|flight|vuelo)\b.*$", "", s).strip()
    return s[:40]


def _flight_place(ev: dict) -> str:
    m = _DEST.search(str(ev.get("title") or ""))
    return _place(m.group(1)) if m else ""


def _vac_place(ev: dict) -> str:
    m = _AFTER_VAC.search(str(ev.get("title") or ""))
    if m and _place(m.group(1)):
        return _place(m.group(1))
    return _place(str(ev.get("location") or "").split(",")[0])


def build_periods(items: list[dict], tz: str | None) -> list[dict]:
    """items: events with a "category". Returns periods: {kind, start, end (ISO dates), place,
    title, refs: [{"source": "calendar", "ref": key, "role", "start"}]}. Vacation ranges that
    touch merge; flights within a day of a vacation join it; other flights become trips (a
    return flight within 21 days joins the outbound one)."""
    vac, flights = [], []
    for ev in items:
        sp = span_dates(ev, tz)
        if sp is None:
            continue
        if ev.get("category") == "vacation":
            vac.append((sp[0], sp[1], ev))
        elif ev.get("category") == "travel" and is_flight(ev):
            flights.append((sp[0], ev))
    vac.sort(key=lambda x: (x[0], x[1]))
    flights.sort(key=lambda x: (x[0], str(x[1].get("start"))))
    periods: list[dict] = []
    for a, b, ev in vac:
        if periods and a <= periods[-1]["_end"] + timedelta(days=1):
            p = periods[-1]
            p["_end"] = max(p["_end"], b)
            p["refs"].append(
                {"source": "calendar", "ref": ev_key(ev), "role": "range", "start": ev.get("start")}
            )
            p["place"] = p["place"] or _vac_place(ev)
            continue
        periods.append(
            {
                "kind": "vacation",
                "_start": a,
                "_end": b,
                "place": _vac_place(ev),
                "refs": [
                    {"source": "calendar", "ref": ev_key(ev), "role": "range", "start": ev.get("start")}
                ],
            }
        )
    loose = []
    for d, ev in flights:
        home = next(
            (p for p in periods if p["_start"] - timedelta(days=1) <= d <= p["_end"] + timedelta(days=1)),
            None,
        )
        if home is None:
            loose.append((d, ev))
            continue
        home["refs"].append(
            {"source": "calendar", "ref": ev_key(ev), "role": "flight", "start": ev.get("start")}
        )
        home["place"] = home["place"] or _flight_place(ev)  # the range's own place wins
    trips: list[dict] = []
    for d, ev in loose:
        if (
            trips
            and d <= trips[-1]["_start"] + timedelta(days=21)
            and len([r for r in trips[-1]["refs"] if r["role"] == "flight"]) < 2
        ):
            t = trips[-1]
            t["_end"] = max(t["_end"], d)
            t["refs"].append(
                {"source": "calendar", "ref": ev_key(ev), "role": "flight", "start": ev.get("start")}
            )
            continue
        trips.append(
            {
                "kind": "travel",
                "_start": d,
                "_end": d,
                "place": _flight_place(ev),
                "refs": [
                    {"source": "calendar", "ref": ev_key(ev), "role": "flight", "start": ev.get("start")}
                ],
            }
        )
    out = []
    for p in sorted(periods + trips, key=lambda x: x["_start"]):
        a, b = p.pop("_start"), p.pop("_end")
        word = "Vacation" if p["kind"] == "vacation" else "Trip"
        p["start"], p["end"] = a.isoformat(), b.isoformat()
        p["title"] = f"{word} {fmt_range(a, b)}" + (f" ({p['place']})" if p["place"] else "")
        out.append(p)
    return out


def period_notice(p: dict, tz: str | None) -> str:
    """'You're on vacation Dec 12-18 (Merida), flight on the 12th at 08:10.'"""
    a, b = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
    place = f" ({p['place']})" if p.get("place") else ""
    head = (
        f"You're on vacation {fmt_range(a, b)}{place}"
        if p["kind"] == "vacation"
        else f"Trip {fmt_range(a, b)}{place}"
    )
    flights = sorted(
        (parse_dt(r.get("start")) for r in p.get("refs") or [] if r.get("role") == "flight"),
        key=lambda x: x or datetime.max.replace(tzinfo=UTC),
    )
    flights = [f for f in flights if f is not None]
    if flights:
        f = local(flights[0], tz)
        head += f", flight on the {ordinal(f.day)} at {f:%H:%M}"
    return head + "."


# ---- diff and notices (pure: the coordinator record and the preview use them) ---------------------


def _signal(
    job: dict,
    source: str,
    category: str,
    ref: str,
    title: str,
    urgency: str,
    *,
    why="",
    due_at=None,
    key_parts=(),
) -> AT.Signal:
    return AT.Signal(
        caller=job["caller"],
        scope=job["scope"],
        owner=job["owner"],
        person=job["person"],
        source=source,
        category=category,
        ref=ref[:200],
        title=title,
        urgency=urgency,
        why=why,
        due_at=due_at,
        dedupe_key=f"{category}:{_sha(*key_parts)}" if key_parts else "",
    )


def _soon(ev: dict, now: datetime, hours: float) -> bool:
    s = parse_dt(ev.get("start"))
    return s is not None and now <= s <= now + timedelta(hours=hours)


def _shelly_own(ev: dict) -> bool:
    return str(ev.get("url") or "").startswith("harbor://")


def diff(old: dict, new: dict) -> dict:
    """Snapshot diff over the part of the window both snapshots cover. Returns {"added",
    "moved": [(old, new)], "cancelled"}. An occurrence is (id, start); one added and one gone
    occurrence of the same id is a move."""
    o_from, o_to = parse_dt(old.get("from")), parse_dt(old.get("to"))
    n_from, n_to = parse_dt(new.get("from")), parse_dt(new.get("to"))
    if None in (o_from, o_to, n_from, n_to):
        return {"added": [], "moved": [], "cancelled": []}
    olds = {ev_key(e): e for e in old.get("events") or []}
    news = {ev_key(e): e for e in new.get("events") or []}

    def inside(e, a, b) -> bool:
        s, en = parse_dt(e.get("start")), parse_dt(e.get("end"))
        return s is not None and s < b and (en or s) > a

    added = [e for k, e in news.items() if k not in olds and inside(e, o_from, o_to)]
    gone = [e for k, e in olds.items() if k not in news and inside(e, n_from, n_to)]
    by_id_a: dict[str, list] = {}
    by_id_g: dict[str, list] = {}
    for e in added:
        by_id_a.setdefault(str(e.get("id")), []).append(e)
    for e in gone:
        by_id_g.setdefault(str(e.get("id")), []).append(e)
    moved, series = [], []
    for i, a in by_id_a.items():
        g = by_id_g.get(i) or []
        if i and len(a) == 1 and len(g) == 1:
            moved.append((g[0], a[0]))
        elif i and a and g:
            # review round 1 (finding 12): several occurrences of one recurring id added and gone
            # = the series moved: one pair (old occurrences, new occurrences), one signal
            by_start = lambda e: str(occ_start(e.get("start")))  # noqa: E731
            series.append((sorted(g, key=by_start), sorted(a, key=by_start)))
    mk = {ev_key(n) for _, n in moved} | {ev_key(o) for o, _ in moved}
    mk |= {ev_key(e) for o_list, n_list in series for e in (*o_list, *n_list)}
    # a changed end (same start) is a move too
    for k, n in news.items():
        o = olds.get(k)
        if o is not None and (
            o.get("end") != n.get("end") or bool(o.get("all_day")) != bool(n.get("all_day"))
        ):
            moved.append((o, n))
    return {
        "added": [e for e in added if ev_key(e) not in mk],
        "moved": moved,
        "series": series,
        "cancelled": [e for e in gone if ev_key(e) not in mk],
    }


def n_changes(d: dict) -> int:
    return len(d["added"]) + len(d["moved"]) + len(d.get("series") or ()) + len(d["cancelled"])


def suspicious(old: dict, new: dict, d: dict, *, truncated: bool, now: datetime) -> str | None:
    """Review round 1, finding 10: why this diff must not produce signals (a re-baseline), or
    None. An empty or truncated read, an empty or stale snapshot, or too many changes at once."""
    olds, news = old.get("events") or [], new.get("events") or []
    if truncated:
        return "truncated read"
    if not news:
        return "empty read"
    if not olds:
        return "empty snapshot"
    taken = parse_dt(old.get("taken_at"))
    if taken is not None and (now - taken).total_seconds() > STALE_SNAPSHOT_S:
        return "stale snapshot"
    n = n_changes(d)
    if n > FLOOD_MAX_CHANGES:
        return f"{n} changes at once"
    if n >= FLOOD_MIN_SHARE_N and n > FLOOD_SHARE * max(len(olds), len(news)):
        return f"{n} changes of {max(len(olds), len(news))} events"
    return None


def diff_signals(d: dict, job: dict, now: datetime, tz: str | None) -> list[AT.Signal]:
    out = []
    for e in d["added"]:
        en = parse_dt(e.get("end")) or parse_dt(e.get("start"))
        if _shelly_own(e) or en is None or en <= now:
            continue
        urg = (
            "now"
            if (_soon(e, now, 3) and e.get("has_attendees"))
            else ("today" if _soon(e, now, 48) else ("week" if e.get("has_attendees") else "fyi"))
        )
        out.append(
            _signal(
                job,
                "calendar",
                "calendar:added",
                ev_key(e),
                f"New on your calendar: '{t3(e.get('title'))}' {fmt_when(e, tz)}",
                urg,
                why="invite" if e.get("has_attendees") else "",
                key_parts=(ev_key(e),),
            )
        )
    for o, n in d["moved"]:
        if _shelly_own(n):
            continue
        ns, os_ = parse_dt(n.get("start")), parse_dt(o.get("start"))
        if ns is None or (ns <= now and (os_ is None or os_ <= now)):
            continue
        soon = _soon(n, now, 48) or _soon(o, now, 48)
        urg = "now" if (_soon(n, now, 3) or _soon(o, now, 3)) else ("today" if soon else "week")
        out.append(
            _signal(
                job,
                "calendar",
                "calendar:moved",
                ev_key(n),
                f"Moved: '{t3(n.get('title'))}' from {fmt_when(o, tz)} to {fmt_when(n, tz)}",
                urg,
                key_parts=(n.get("id"), n.get("start"), n.get("end")),
            )
        )
    for o_list, n_list in d.get("series") or ():
        n, o = n_list[0], o_list[0]
        if _shelly_own(n):
            continue
        future = [e for e in n_list if (parse_dt(e.get("start")) or now) > now]
        if not future:
            continue
        nxt = future[0]
        old_nxt = next((e for e in o_list if (parse_dt(e.get("start")) or now) > now), o)
        soon = _soon(nxt, now, 48) or _soon(old_nxt, now, 48)
        urg = "now" if (_soon(nxt, now, 3) or _soon(old_nxt, now, 3)) else ("today" if soon else "week")
        out.append(
            _signal(
                job,
                "calendar",
                "calendar:moved",
                ev_key(nxt),
                f"Series moved: '{t3(nxt.get('title'))}' from {fmt_when(old_nxt, tz)} to {fmt_when(nxt, tz)}"
                f" ({len(n_list)} occurrences in view)",
                urg,
                key_parts=("series", n.get("id"), *(e.get("start") for e in n_list)),
            )
        )
    for e in d["cancelled"]:
        s = parse_dt(e.get("start"))
        if _shelly_own(e) or s is None or s <= now:
            continue
        urg = "now" if _soon(e, now, 3) else ("today" if _soon(e, now, 48) else "week")
        out.append(
            _signal(
                job,
                "calendar",
                "calendar:cancelled",
                ev_key(e),
                f"Cancelled or removed: '{t3(e.get('title'))}' ({fmt_when(e, tz)})",
                urg,
                key_parts=(ev_key(e),),
            )
        )
    return out


_VIRTUAL = re.compile(
    r"zoom|teams|meet\.google|google meet|webex|skype|facetime|https?://|llamada|\bcall\b", re.I
)


def physical(loc) -> bool:
    s = str(loc or "").strip()
    return bool(s) and not _VIRTUAL.search(s)


def _norm_place(loc) -> str:
    return re.sub(r"\s+", " ", str(loc or "").split("\n")[0].split(",")[0]).strip().lower()


def _timed(events: list[dict]) -> list[tuple[datetime, datetime, dict]]:
    out, seen = [], set()
    for e in events:
        if e.get("all_day"):
            continue
        s, en = parse_dt(e.get("start")), parse_dt(e.get("end"))
        if s is None or en is None or en <= s:
            continue
        dup = (str(e.get("title") or "").strip().lower(), s, en)
        if dup in seen:  # the same meeting on two calendars
            continue
        seen.add(dup)
        out.append((s, en, e))
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def notices(
    events: list[dict],
    classes: dict[str, str],
    periods: list[dict],
    job: dict,
    now: datetime,
    tz: str | None,
) -> list[AT.Signal]:
    """Design 6.7 notices over the watch window: overlaps today/tomorrow, period within 14 days,
    work during a vacation, an event during a flight, tight gaps between two places, prep.
    `classes`: event key -> category (stored class, else the code rule)."""
    out: list[AT.Signal] = []
    today = local(now, tz).date()
    timed = _timed(events)
    flights = [(s, en, e) for s, en, e in timed if classes.get(ev_key(e)) == "travel" and is_flight(e)]
    fkeys = {ev_key(e) for _, _, e in flights}

    # overlaps today or tomorrow (two of his events at the same time; flights are conflicts below)
    for i, (s1, e1, a) in enumerate(timed):
        if local(s1, tz).date() > today + timedelta(days=1) or e1 <= now:
            continue
        for s2, _e2, b in timed[i + 1 :]:
            if s2 >= e1:
                break
            if ev_key(a) in fkeys or ev_key(b) in fkeys:
                continue
            ka, kb = sorted((ev_key(a), ev_key(b)))
            out.append(
                _signal(
                    job,
                    "calendar",
                    "calendar:overlap",
                    ka,
                    f"Overlap {fmt_day(local(s2, tz).date())}: '{t3(a.get('title'), 50)}'"
                    f" {local(s1, tz):%H:%M}"
                    f" and '{t3(b.get('title'), 50)}' {local(s2, tz):%H:%M}",
                    "today",
                    key_parts=(ka, kb),
                )
            )

    # periods: a notice 14 days ahead; work meetings inside a vacation
    for p in periods:
        try:
            a, b = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
        except (KeyError, ValueError):
            continue
        pid = str(p.get("period_id") or p["start"])
        if today <= a <= today + timedelta(days=NOTICE_DAYS):
            out.append(
                _signal(
                    job,
                    "calendar",
                    "calendar:period",
                    f"period:{pid}",
                    period_notice(p, tz),
                    "week",
                    why="period starts within 14 days",
                    key_parts=(pid, p["kind"], p["start"], p["end"]),
                )
            )
        if p["kind"] == "vacation" and today <= a <= today + timedelta(days=3):
            out.append(
                _signal(
                    job,
                    "calendar",
                    "calendar:prep",
                    f"period:{pid}",
                    f"Vacation starts {fmt_day(a)}: set your out-of-office and check travel papers.",
                    "today",
                    key_parts=("ooo", pid, p["start"]),
                )
            )
        if p["kind"] != "vacation":
            continue
        for s, _en, e in timed:
            d = local(s, tz).date()
            if a <= d <= b and classes.get(ev_key(e)) == "work" and s > now:
                out.append(
                    _signal(
                        job,
                        "calendar",
                        "calendar:conflict",
                        ev_key(e),
                        f"Work meeting '{t3(e.get('title'), 60)}' on {fmt_day(d)} {local(s, tz):%H:%M}"
                        f" is during your vacation {fmt_range(a, b)}",
                        "today",
                        key_parts=("vacation", ev_key(e), pid),
                    )
                )

    # an event during a flight
    for fs, fe, f in flights:
        for s, en, e in timed:
            if ev_key(e) == ev_key(f) or ev_key(e) in fkeys or en <= now:
                continue
            if s < fe and fs < en:
                out.append(
                    _signal(
                        job,
                        "calendar",
                        "calendar:conflict",
                        ev_key(e),
                        f"'{t3(e.get('title'), 60)}' at {local(s, tz):%H:%M}"
                        f" on {fmt_day(local(s, tz).date())}"
                        f" is during your flight ({local(fs, tz):%H:%M}-{local(fe, tz):%H:%M})",
                        "today",
                        key_parts=("flight", ev_key(e), ev_key(f)),
                    )
                )

    # back-to-back events in two places (v1: no ETA, flag the tight gap)
    for (s1, e1, a), (s2, _e2, b) in zip(timed, timed[1:], strict=False):
        if s2 <= now or local(s1, tz).date() != local(s2, tz).date():
            continue
        gap = (s2 - e1).total_seconds() / 60
        if not (0 <= gap <= TIGHT_GAP_MIN) or not physical(b.get("location")):
            continue
        if physical(a.get("location")) and _norm_place(a.get("location")) == _norm_place(b.get("location")):
            continue
        d2 = local(s2, tz).date()
        out.append(
            _signal(
                job,
                "calendar",
                "calendar:travel",
                ev_key(b),
                f"'{t3(b.get('title'), 50)}' at {local(s2, tz):%H:%M}"
                f" in {t3(str(b.get('location')).split(',')[0], 40)}"
                f" right after '{t3(a.get('title'), 50)}' (ends {local(e1, tz):%H:%M});"
                f" leave by {local(e1, tz):%H:%M}",
                "today" if d2 <= today + timedelta(days=1) else "week",
                why="tight gap between two places (no travel time computed)",
                key_parts=(ev_key(a), ev_key(b)),
            )
        )

    # prep: flight check-in; appointments and school with notes that ask for something
    for s, _en, e in timed:
        if s <= now:
            continue
        if ev_key(e) in fkeys and s <= now + timedelta(hours=48):
            out.append(
                _signal(
                    job,
                    "calendar",
                    "calendar:prep",
                    ev_key(e),
                    f"Check in for your flight {fmt_day(local(s, tz).date())} at {local(s, tz):%H:%M}"
                    " (opens about 24 h before)",
                    "today",
                    due_at=iso_utc(s - timedelta(hours=24)),
                    key_parts=("checkin", ev_key(e)),
                )
            )
        hints = [h for h in e.get("prep") or [] if h in PREP_WORDS]
        if (
            hints
            and classes.get(ev_key(e)) in ("appointment", "kids_school")
            and s <= now + timedelta(days=3)
        ):
            out.append(
                _signal(
                    job,
                    "calendar",
                    "calendar:prep",
                    ev_key(e),
                    f"'{t3(e.get('title'), 60)}' {fmt_when(e, tz)}: the notes mention {', '.join(hints)}",
                    "today",
                    key_parts=("notes", ev_key(e), *hints),
                )
            )
    return out


# prep hints the worker derives from notes (the notes themselves never leave the worker)
PREP_WORDS = {
    "fasting": re.compile(r"\b(ayuno|ayunas|fasting|fast for)\b", re.I),
    "things to bring": re.compile(r"\b(traer|llevar|bring)\b", re.I),
    "papers": re.compile(
        r"\b(documentos|papeles|papers|identificaci[oó]n|ine|pasaporte|passport|receta|estudios)\b", re.I
    ),
}


def prep_hints(notes) -> list[str]:
    s = str(notes or "")
    return [k for k, rx in PREP_WORDS.items() if rx.search(s)]


def routines(events: list[dict], tz: str | None, now: datetime) -> list[dict]:
    """Routine candidates: the same title on the same weekday and time at least 4 times."""
    groups: dict[tuple, list[dict]] = {}
    for e in events:
        if e.get("all_day"):
            continue
        s = parse_dt(e.get("start"))
        title = re.sub(r"\s+", " ", str(e.get("title") or "")).strip()
        if s is None or not title:
            continue
        ls = local(s, tz)
        groups.setdefault((title.lower(), ls.weekday(), f"{ls:%H:%M}"), []).append(e)
    out = []
    for (_t, wd, hm), evs in groups.items():
        if len(evs) < 4:
            continue
        e = evs[0]
        out.append(
            {
                "title": t3(e.get("title"), 80),
                "weekday": _WEEKDAYS[wd],
                "time": hm,
                "count": len(evs),
                "calendar": t3(e.get("calendar"), 40),
                "ref": str(e.get("id") or "")[:200],
            }
        )
    out.sort(key=lambda r: (-r["count"], r["title"]))
    return out[:MAX_ROUTINES]


def reminder_signals(items: list[dict], job: dict, now: datetime, tz: str | None) -> list[AT.Signal]:
    """His own reminders: the due-today list and the overdue count for the morning brief. Never
    an urgency that can push and never a due_at (his phone already notifies him; design 6.1)."""
    today = local(now, tz).date()
    due_today, overdue = [], []
    for r in items:
        if r.get("completed") or str(r.get("url") or "").startswith("harbor://"):
            continue
        d = parse_dt(r.get("due"))
        if d is None:
            continue
        ld = local(d, tz)
        if ld.date() == today:
            due_today.append(r)
        elif d < now:
            overdue.append(r)

    def by_list(rs) -> str:
        n: dict[str, int] = {}
        for r in rs:
            k = t3(r.get("list"), 30) or "?"
            n[k] = n.get(k, 0) + 1
        return ", ".join(f"{k} {v}" for k, v in sorted(n.items(), key=lambda x: (-x[1], x[0])))

    out = []
    day = today.isoformat()
    if due_today:
        out.append(
            _signal(
                job,
                "reminders",
                "reminders:due_today",
                f"reminders:{day}",
                f"{len(due_today)} reminder{'s' if len(due_today) != 1 else ''} due today"
                f" ({by_list(due_today)})",
                "today",
                key_parts=("due", day),
            )
        )
    if overdue:
        out.append(
            _signal(
                job,
                "reminders",
                "reminders:overdue",
                f"reminders:{day}",
                f"{len(overdue)} overdue reminder{'s' if len(overdue) != 1 else ''} ({by_list(overdue)})",
                "fyi",
                key_parts=("overdue", day),
            )
        )
    return out


# ---- jobs and the hooks (coordinator, plain code) -------------------------------------------------


def is_calendar_job(job) -> bool:
    try:
        cfg = json.loads(job["config"] or "{}")
    except (TypeError, ValueError, KeyError, IndexError):
        return False
    return cfg.get("source") in SOURCES and cfg.get("awareness") is True


def source_of(job) -> str:
    return json.loads(job["config"] or "{}").get("source")


def jobs(db, sources=SOURCES) -> list:
    return [
        r
        for r in db.query("SELECT * FROM job WHERE status IN ('active','paused','failing') ORDER BY job_id")
        if is_calendar_job(r) and source_of(r) in sources
    ]


def create_jobs(db, *, caller: str, scope: str, owner: str, tz: str, creator: str = "owner") -> list[int]:
    """The three jobs of a scope (idempotent). Their `next_run_at` stays NULL: the hooks fire them."""
    from agent_harbor.engine.store import EngineStore, JobSpec

    have = {source_of(r) for r in jobs(db) if r["scope"] == scope}
    ids = []
    for src in SOURCES:
        if src in have:
            continue
        spec = JobSpec(
            caller=caller,
            scope=scope,
            owner=owner,
            creator=creator,
            kind="run" if src == SRC_CLS else "watch",
            title=TITLES[src],
            schedule=SCHEDULE_TEXT[src],
            tz=tz,
            config={"source": src, "awareness": True},
            catch_up="skip",
        )
        jid = EngineStore(db).create_job(spec)
        with db.tx() as c:  # the engine scheduler never fires it: the awareness hook does
            c.execute("UPDATE job SET next_slot=NULL, next_run_at=NULL WHERE job_id=?", (jid,))
        ids.append(jid)
    return ids


def slot_for(source: str, now: datetime, tz: str | None) -> datetime:
    """The current slot (UTC): 15 min by day, hourly at night (calendar); 30 min (reminders);
    local midnight (the daily classification)."""
    ln = local(now, tz)
    if source == SRC_CLS:
        s = ln.replace(hour=0, minute=0, second=0, microsecond=0)
    elif source == SRC_REM:
        s = ln.replace(minute=(ln.minute // 30) * 30, second=0, microsecond=0)
    elif DAY_START <= ln.hour < DAY_END:
        s = ln.replace(minute=(ln.minute // 15) * 15, second=0, microsecond=0)
    else:
        s = ln.replace(minute=0, second=0, microsecond=0)
    return s.astimezone(UTC)


def _conversation(co) -> int:
    from agent_harbor.engine.email_path import MINI

    email = getattr(co, "email", None)
    if email is not None and hasattr(email, "_conversation"):
        return email._conversation()  # the Matters topic, like every engine task
    chat = int(co.cfg.authorized_user_id)
    return int(co.db.conversation_for(chat, None, None, "General", MINI)["conversation_id"])


def fire(co, job, now: datetime) -> int | None:
    """Enqueue the job's worker step for the current slot. None: not due (slot done) or the
    previous run is still open (worker busy or offline: never two at once)."""
    from agent_harbor.engine.email_path import ENGINE_CAPABILITY, MINI
    from agent_harbor.engine.store import EngineStore

    if job["status"] != "active":  # task 0127: engine.jobs.FIRES; "failing" = stopped
        return None
    db = co.db
    busy = db.one(
        "SELECT e.task_id FROM engine_task e JOIN task t ON t.task_id = e.task_id"
        f" WHERE e.job_id=? AND e.mode='watch' AND t.status IN ({','.join('?' * len(OPEN_TASK_STATES))})",
        (job["job_id"], *OPEN_TASK_STATES),
    )
    if busy is not None:
        return None
    store = EngineStore(db)
    slot = slot_for(source_of(job), now, job["tz"])
    with db.tx() as c:
        run_id = store.insert_run(job, slot, "dispatched", False)
        if run_id is None:
            return None
        spec = {"engine": "watch", "job_id": job["job_id"], "run_id": run_id}
        tid = db.create_task(_conversation(co), json.dumps(spec, sort_keys=True), MINI, kind="chat")
        c.execute("UPDATE task SET required_capability=? WHERE task_id=?", (ENGINE_CAPABILITY, tid))
        c.execute(
            "INSERT INTO engine_task (task_id, caller, scope, owner, mode, job_id, run_id, created_at)"
            " VALUES (?,?,?,?, 'watch', ?, ?, ?)",
            (tid, job["caller"], job["scope"], job["owner"], job["job_id"], run_id, db.now()),
        )
        c.execute("UPDATE job_run SET task_id=? WHERE run_id=?", (tid, run_id))
        c.execute(
            "UPDATE job SET last_slot=?, last_run_at=?, updated_at=? WHERE job_id=?",
            (iso_utc(slot), db.now(), db.now(), job["job_id"]),
        )
    return tid


def _tick(co, now, sources) -> list[int]:
    out = []
    for job in jobs(co.db, sources):
        try:
            tid = fire(co, job, now)
        except Exception:  # noqa: BLE001 - one bad job must not stop the others
            log.exception("calendar: job %s could not be fired", job["job_id"])
            continue
        if tid is not None:
            out.append(tid)
    return out


def calendar_watch_tick(co, now) -> list[int]:
    """Hook (every 300 s, switch `calendar_watch`): the calendar watch and the daily
    classification of every scope that has the jobs. Returns the task ids queued."""
    return _tick(co, now, (SRC_CAL, SRC_CLS))


def reminders_watch_tick(co, now) -> list[int]:
    """Hook (every 300 s, switch `reminders_watch`): the reminders observer."""
    return _tick(co, now, (SRC_REM,))


# ---- lease (inside Database.lease_next's transaction) ---------------------------------------------


def _person(c, job) -> str:
    from agent_harbor import profile as PF

    return PF.person_of_scope(c, job["scope"]) or job["owner"]


def calendar_lease(c, et, job, now: datetime | None = None) -> dict:
    from agent_harbor.awareness import switches as SW
    from agent_harbor.awareness.models import lease_model
    from agent_harbor.engine import budget as B

    now = now or datetime.now(UTC)
    src = source_of(job)
    closed = {"mode": "closed", "job_id": et["job_id"], "run_id": et["run_id"]}
    if job["status"] not in ("active", "failing"):
        return {**closed, "decision": "job not active"}
    try:
        if not SW.enabled(SWITCH[src]):  # switched off after the task was queued
            return {**closed, "decision": f"switch {SWITCH[src]} off"}
    except KeyError:
        pass
    person = _person(c, job)
    out = {
        "mode": "calendar",
        "what": {SRC_CAL: "watch", SRC_REM: "reminders", SRC_CLS: "classify"}[src],
        "job_id": job["job_id"],
        "run_id": et["run_id"],
        "person": person,
        "scope": job["scope"],
        "caller": job["caller"],
        "tz": job["tz"],
        "window_days": WINDOW_DAYS,
    }
    if src != SRC_CLS:
        return out
    calmap = {
        r["external_id"]: r["category"]
        for r in c.execute(
            "SELECT external_id, category FROM data_map WHERE person=? AND scope=? AND source='calendar'",
            (person, job["scope"]),
        )
    }
    known = {
        f"{r['event_id']}|{occ_start(r['occurrence_start'])}": [
            r["content_sha256"],
            r["verdict_by"],
            r["category"],
        ]
        for r in c.execute(
            "SELECT event_id, occurrence_start, content_sha256, verdict_by, category FROM calendar_class"
            " WHERE person=? AND scope=? ORDER BY class_id DESC LIMIT ?",
            (person, job["scope"], KNOWN_IN_LEASE),
        )
    }
    out.update(
        back_days=CLASSIFY_BACK,
        ahead_days=CLASSIFY_AHEAD,
        calmap=calmap,
        known=known,
        max_items=MAX_MODEL_ITEMS,
        timeout_s=MODEL_TIMEOUT_S,
        budget=B.model_allowed(c, job["owner"], now),
        model=lease_model(
            c, "calendar_classify", person, job["scope"], job=json.loads(job["config"] or "{}")
        ),
    )
    return out


# ---- record (inside EmailPath.on_complete's transaction) ------------------------------------------


def snapshot_dir(cfg) -> Path:
    return Path(cfg.data_dir) / "awareness"


def _write_snapshot(cfg, job, run_id, obj: dict) -> tuple[Path, str]:
    d = snapshot_dir(cfg)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps(obj, sort_keys=True, ensure_ascii=False)
    path = d / f"{source_of(job)}-{job['job_id']}-{run_id or 0}.json"
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return path, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_snapshot(path) -> dict | None:
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _cleanup(cfg, job, keep: set[str]) -> None:
    for p in snapshot_dir(cfg).glob(f"{source_of(job)}-{job['job_id']}-*.json"):
        if str(p) not in keep:
            try:
                p.unlink()
            except OSError:
                pass


def _set_cursor(db, job, path: Path, digest: str) -> None:
    with db.tx() as c:
        c.execute(
            "INSERT INTO watch_cursor (job_id, caller, scope, owner, source, page_hash, snapshot_path,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (job_id) DO UPDATE SET"
            " source=excluded.source, page_hash=excluded.page_hash,"
            " snapshot_path=excluded.snapshot_path, updated_at=excluded.updated_at",
            (
                job["job_id"],
                job["caller"],
                job["scope"],
                job["owner"],
                source_of(job),
                digest,
                str(path),
                db.now(),
            ),
        )


def _service(job) -> str:
    return f"awareness_{source_of(job)}"


def _finish(db, et, ok: bool, error: str | None = None) -> None:
    from agent_harbor.engine.store import EngineStore

    if et["run_id"] is not None:
        EngineStore(db).finish_run(et["run_id"], ok, error)


def _failed(co, job, et, error: str | None) -> None:
    """No signal, no cursor move. One incident once the watcher had no good run for 2 h."""
    from agent_harbor import incidents
    from agent_harbor.db.repository import parse_iso

    db = co.db
    _finish(db, et, False, (error or "worker read failed")[:300])
    if source_of(job) == SRC_CLS:
        return  # the daily run: tomorrow tries again; nothing urgent
    cur = db.one("SELECT updated_at FROM watch_cursor WHERE job_id=?", (job["job_id"],))
    last_ok = (cur["updated_at"] if cur is not None else None) or job["created_at"]
    try:
        down_s = (db.clock() - parse_iso(last_ok)).total_seconds()
    except (TypeError, ValueError):
        return
    if down_s < INCIDENT_AFTER_S:
        return
    svc = _service(job)
    incidents.record_event(
        db,
        incidents.harbor_event(
            svc,
            "failing",
            "warning",
            f"Agent Harbor: {TITLES[source_of(job)].lower()} cannot read",
            f"No good read for {int(down_s // 3600)} h (last error: {(error or '?')[:200]}). Nothing is "
            "signalled from it until it reads again; the snapshot is unchanged.",
            f"{svc}:down:{last_ok}",  # one event per outage
        ),
    )


def _recovered(co, job) -> None:
    from agent_harbor import incidents

    svc = _service(job)
    inc = incidents.active_incident(co.db, svc)
    if inc is None:
        return
    incidents.record_event(
        co.db,
        incidents.harbor_event(
            svc,
            "recovered",
            "info",
            f"Agent Harbor: {TITLES[source_of(job)].lower()} reads again",
            "The watcher read successfully.",
            f"{svc}:recovered:{co.db.now()}",
        ),
    )


def _who(job, person: str) -> dict:
    return {"caller": job["caller"], "scope": job["scope"], "owner": job["owner"], "person": person}


def _submit(co, sigs: list[AT.Signal]) -> int:
    # review round 1 (finding 4): with `attention_delivery` off the signals are sent directly
    return AT.submit_all(co, sigs, "calendar")


def _cal_info(db, person: str, scope: str, calendars) -> dict:
    info = {}
    for cal in calendars if isinstance(calendars, list) else []:
        if isinstance(cal, dict) and cal.get("id"):
            info[str(cal["id"])] = {
                "title": str(cal.get("title") or ""),
                "source": str(cal.get("source") or ""),
            }
    for r in db.query(
        "SELECT external_id, category FROM data_map WHERE person=? AND scope=? AND source='calendar'",
        (person, scope),
    ):
        info.setdefault(r["external_id"], {})["category"] = r["category"]
    return info


def _classes_for(db, person: str, scope: str, events: list[dict], cal_info: dict, tz) -> dict[str, str]:
    out: dict[str, str] = {}
    stored = {}
    for r in db.query(
        "SELECT event_id, occurrence_start, category FROM calendar_class WHERE person=? AND scope=?"
        " AND occurrence_start >= ?",
        (person, scope, (db.clock() - timedelta(days=40)).date().isoformat()),
    ):
        stored[f"{r['event_id']}|{occ_start(r['occurrence_start'])}"] = r["category"]
    for e in events:
        k = ev_key(e)
        if k in stored:
            out[k] = stored[k]
        else:
            r = classify_rule(e, cal_info, tz)
            if r:
                out[k] = r[0]
    return out


def _active_periods(db, person: str, scope: str, today: date) -> list[dict]:
    out = []
    for r in db.query(
        "SELECT * FROM calendar_period WHERE person=? AND scope=? AND status='active' AND end >= ?"
        " ORDER BY start",
        (person, scope, today.isoformat()),
    ):
        try:
            refs = json.loads(r["source_refs"] or "[]")
        except ValueError:
            refs = []
        out.append(
            {
                "period_id": r["period_id"],
                "kind": r["kind"],
                "title": r["title"],
                "start": r["start"],
                "end": r["end"],
                "place": r["place"],
                "refs": refs if isinstance(refs, list) else [],
            }
        )
    return out


def _clean_events(raw) -> list[dict]:
    keys = (
        "id",
        "calendar",
        "calendar_id",
        "title",
        "start",
        "end",
        "all_day",
        "location",
        "url",
        "has_attendees",
        "prep",
    )
    out = []
    for e in raw if isinstance(raw, list) else []:
        if isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("start"), str):
            out.append({k: e.get(k) for k in keys})
    return out


def record(co, et, agent_id: str, ok: bool, rep: dict, error: str | None) -> None:
    """EmailPath.on_complete for an awareness calendar job (inside its savepoint)."""
    from agent_harbor.engine.store import EngineStore

    db = co.db
    job = EngineStore(db).job(et["job_id"])
    if job is None:
        return
    if not ok or rep.get("failed"):
        _failed(co, job, et, error or rep.get("error"))
        return
    if rep.get("mode") == "closed":
        _finish(db, et, True, None)
        return
    src = source_of(job)
    if src == SRC_CLS:
        _record_classify(co, job, et, rep)
    else:
        _record_watch(co, job, et, rep, src)
    _recovered(co, job)


def _record_watch(co, job, et, rep: dict, src: str) -> None:
    db = co.db
    tz = job["tz"]
    with db.tx() as c:
        person = _person(c, job)
    cur = db.one("SELECT snapshot_path FROM watch_cursor WHERE job_id=?", (job["job_id"],))
    old_path = cur["snapshot_path"] if cur is not None else None
    old = _read_snapshot(old_path)
    now = db.clock()
    who = _who(job, person)
    sigs: list[AT.Signal] = []
    rebaseline = None
    if src == SRC_CAL:
        new = {
            "from": rep.get("from"),
            "to": rep.get("to"),
            "events": _clean_events(rep.get("events")),
            "taken_at": db.now(),
        }
        if old is not None:  # the first good run is a silent baseline
            d = diff(old, new)
            rebaseline = suspicious(old, new, d, truncated=bool(rep.get("truncated")), now=now)
            if rebaseline is not None:
                log.info("calendar job %s: re-baseline without signals (%s)", job["job_id"], rebaseline)
            else:
                cal_info = _cal_info(db, person, job["scope"], rep.get("calendars"))
                classes = _classes_for(db, person, job["scope"], new["events"], cal_info, tz)
                periods = _active_periods(db, person, job["scope"], local(now, tz).date())
                sigs = diff_signals(d, who, now, tz) + notices(new["events"], classes, periods, who, now, tz)
    else:
        items = [
            {k: r.get(k) for k in ("id", "list", "title", "due", "completed", "url")}
            for r in rep.get("reminders") or []
            if isinstance(r, dict) and isinstance(r.get("id"), str)
        ]
        new = {"taken_at": db.now(), "reminders": items, "truncated": bool(rep.get("truncated"))}
        if old is not None:
            sigs = reminder_signals(items, who, now, tz)
    path, digest = _write_snapshot(co.cfg, job, et["run_id"], new)
    _set_cursor(db, job, path, digest)
    n = _submit(co, sigs)
    _cleanup(co.cfg, job, {str(path)})
    _finish(db, et, True, None)
    db.audit(
        "coordinator",
        f"awareness.{src}",
        "baseline" if old is None or rebaseline else "ok",
        entity=f"job:{job['job_id']}",
        metadata={
            "signals": n,
            "items": len(new.get("events") or new.get("reminders") or []),
            "rebaseline": rebaseline,
        },
    )


def _record_classify(co, job, et, rep: dict) -> None:
    from agent_harbor.awareness import memory as MEM
    from agent_harbor.awareness.models import check_lease_model
    from agent_harbor.engine import budget as B

    db = co.db
    with db.tx() as c:
        person = _person(c, job)
    scope, now = job["scope"], db.now()
    # periods first (classes point at them)
    period_of: dict[str, int] = {}
    kept: set[int] = set()
    for p in rep.get("periods") or []:
        if not isinstance(p, dict) or p.get("kind") not in CATEGORIES:
            continue
        try:
            date.fromisoformat(str(p.get("start"))), date.fromisoformat(str(p.get("end")))
        except ValueError:
            continue
        refs = [r for r in p.get("refs") or [] if isinstance(r, dict)][:50]
        title = t3(p.get("title"), 120) or p["kind"]
        place = t3(p.get("place"), 40)
        with db.tx() as c:
            row = c.execute(
                "SELECT period_id, status FROM calendar_period WHERE person=? AND scope=? AND kind=?"
                " AND status IN ('active','dismissed') AND start <= ? AND end >= ?"
                " ORDER BY period_id LIMIT 1",
                (person, scope, p["kind"], p["end"], p["start"]),
            ).fetchone()
            if row is not None and row["status"] == "dismissed":
                kept.add(int(row["period_id"]))
                continue  # he dismissed it: stays dismissed
            if row is not None:
                pid = int(row["period_id"])
                c.execute(
                    "UPDATE calendar_period SET title=?, start=?, end=?, place=?, source_refs=?,"
                    " updated_at=? WHERE period_id=?",
                    (title, p["start"], p["end"], place, json.dumps(refs, sort_keys=True), now, pid),
                )
            else:
                pid = int(
                    c.execute(
                        "INSERT INTO calendar_period (person, scope, kind, title, start, end, place,"
                        " source_refs, confidence, status, created_by, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?, 'active', ?, ?, ?)",
                        (
                            person,
                            scope,
                            p["kind"],
                            title,
                            p["start"],
                            p["end"],
                            place,
                            json.dumps(refs, sort_keys=True),
                            0.9,
                            f"job:{job['job_id']}",
                            now,
                            now,
                        ),
                    ).lastrowid
                )
        kept.add(pid)
        for r in refs:
            period_of[str(r.get("ref"))] = pid
    # active periods inside the scanned window that the run did not produce again: gone
    scanned = rep.get("scanned") or {}
    if (
        rep.get("periods") is not None
        and not rep.get("truncated")  # a cut read may miss a period: never supersede on it
        and scanned.get("from")
        and scanned.get("to")
    ):
        with db.tx() as c:
            for r in c.execute(
                "SELECT period_id FROM calendar_period WHERE person=? AND scope=? AND status='active'"
                " AND start >= ? AND start <= ?",
                (person, scope, scanned["from"], scanned["to"]),
            ).fetchall():
                if int(r["period_id"]) not in kept:
                    c.execute(
                        "UPDATE calendar_period SET status='superseded', updated_at=? WHERE period_id=?",
                        (now, r["period_id"]),
                    )
    n_cls = 0
    with db.tx() as c:
        for cl in rep.get("classes") or []:
            if not isinstance(cl, dict) or cl.get("category") not in CATEGORIES:
                continue
            eid, occ = str(cl.get("event_id") or ""), occ_start(cl.get("occurrence_start"))
            if not eid or not occ or cl.get("verdict_by") not in ("hint", "model"):
                continue
            conf = cl.get("confidence")
            conf = float(conf) if isinstance(conf, (int, float)) and 0 <= conf <= 1 else 0.5
            pid = period_of.get(f"{eid}|{occ}")
            cur = c.execute(
                "INSERT INTO calendar_class (person, scope, event_id, occurrence_start, calendar_id,"
                " category,"
                " period_id, confidence, verdict_by, content_sha256, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT (person, event_id, occurrence_start) DO UPDATE SET"
                " category=excluded.category, period_id=excluded.period_id, confidence=excluded.confidence,"
                " verdict_by=excluded.verdict_by, content_sha256=excluded.content_sha256,"
                " calendar_id=excluded.calendar_id, updated_at=excluded.updated_at"
                " WHERE calendar_class.verdict_by <> 'owner'",  # his answer always wins
                (
                    person,
                    scope,
                    eid[:300],
                    occ[:40],
                    str(cl.get("calendar_id") or "")[:300],
                    cl["category"],
                    pid,
                    conf,
                    cl["verdict_by"],
                    str(cl.get("sha") or "")[:64],
                    now,
                    now,
                ),
            )
            n_cls += cur.rowcount
        # periods also point at classes already stored (unchanged events are not re-reported)
        for key, pid in period_of.items():
            eid, _, occ = key.partition("|")
            c.execute(
                "UPDATE calendar_class SET period_id=? WHERE person=? AND event_id=? AND occurrence_start=?",
                (pid, person, eid, occ),
            )
    if rep.get("model_run") is True:
        B.record(
            db,
            caller=job["caller"],
            scope=scope,
            owner=job["owner"],
            kind="calendar",
            job_id=job["job_id"],
            run_id=et["run_id"],
            task_id=et["task_id"],
            cost=rep.get("cost_usd"),
            model=check_lease_model(rep.get("model"), "calendar_classify"),
        )
    n_mem = 0
    for r in (rep.get("routines") or [])[:MAX_ROUTINES]:
        if not isinstance(r, dict) or not r.get("title"):
            continue
        text = (
            f"Usually {r.get('weekday')}s at {r.get('time')}: {t3(r.get('title'), 80)}"
            f" ({t3(r.get('calendar'), 40)})"
        )
        try:
            # A1 refuses (None) bad or known lines itself; T3 titles wait for his tap (pending)
            mid = MEM.add_fact(
                db,
                person,
                scope,
                "routine",
                t3(r.get("title"), 80),
                text,
                "observed",
                "calendar",
                f"calendar:{str(r.get('ref') or '')[:180]}",
                status="pending",
            )
            n_mem += int(mid is not None)
        except Exception:  # noqa: BLE001 - a memory bug must not fail the calendar run
            log.exception("calendar: routine candidate not written to memory")
    _finish(db, et, True, None)
    db.audit(
        "coordinator",
        "awareness.calendar_classify",
        "ok",
        entity=f"job:{job['job_id']}",
        metadata={
            "classes": n_cls,
            "periods": len(kept),
            "routines": n_mem,
            "model_run": rep.get("model_run") is True,
        },
    )


# ---- preview (worker side; the code lives with the worker step) ----------------------------------


def preview_run(cfg, eng: dict, tick) -> dict:
    """Called only by worker/preview_runner.py on the worker; EventKit is read there."""
    worker = importlib.import_module("agent_harbor.worker.engine_calendar")
    return worker.preview_run(cfg, eng, tick)
