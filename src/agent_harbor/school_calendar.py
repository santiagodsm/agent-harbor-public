"""School events into the family calendar (task 0120 S1b). Pure code, standard library only: both
sides use it. The worker (school_worker.calendar_step) plans and writes; the coordinator
(school.record) plans again from the items it validated and records what was written.

Goal: add the relevant school items to the shared family calendar, without duplicates and with
sensible alerts. So:

- Automatic, no per-event approval. The write goes through the engine executor (engine/executor.py
  `Executor.perform`, harbor-mac `cal create --target family`), the same path the email, web and
  travel paths use. Every event carries `harbor://action/<key>`, so harbor-mac's own idempotency,
  the outcome-unknown lookup and [Undo] (`cal delete --url`) work unchanged.
- Only the model's schema output can make an event, never the text it read (T3). An item becomes
  an event only when the brief step proposed `calendar_event` AND code agrees: a valid citation
  (school.validate_items already dropped the rest), a date from today to MAX_AHEAD_DAYS ahead,
  the child known from the profile (never from the text), for the child's grade or the whole
  school (a class-only or unsure item stays in the brief), not cited from the calendar itself.
  Titles lose links and control characters; notes are fixed code text (no T3 text).
- Duplicates: the record key is sha256 of (person, scope, child, source citation); a key already
  recorded is never planned again (reruns, replaced PDFs with the same item). The worker also
  reads the family calendar for those days and skips an event already there for the same day
  with a matching title (normalized, fuzzy; an event naming another child does not match).
- Schoolwide items and school mates (review 2026-10-30): children of the same person and scope at
  the same school share ONE event for a schoolwide item, titled with all their names ("Maya and
  Stefanie: No school"). Its key uses the group ("schoolwide:maya+stefanie") instead of the child, so
  the same source cited from either child gives the same key, and the mates' recorded rows dedupe
  it (by key, or same day and matching title with all the names as "mine"). Grade items keep one
  event per child, deduped against the child's own rows only.
- Alerts ("common sense"), chosen per event (2026-10-30): the brief step's schema output gives each
  item `alerts`, 1 to 3 entries {"before_minutes": int}, picked for what the family has to do and
  when (a costume to buy: about a week before and the evening before; a form to sign: a few days
  before; a no-school day: the evening before; a 10:00 assembly: the evening before and about an
  hour before). Code checks them (`model_alarms`): each 15 minutes to 21 days before the start;
  one that would fire in quiet hours (21:30 to 07:00 local) moves to 18:00 that evening when it
  falls late in the evening, or to 07:30 when it falls in the night or early morning (18:00 the
  evening before instead when 07:30 would not be at least 15 minutes before the start); past ones
  are dropped; no duplicate times; at most 3. Only the schema field counts, never the event text
  (T3). When nothing usable is left (missing, empty, all invalid or past) the fixed rules apply
  (`alarms_for`): `prep` (something to buy, make, bring, sign, pay or practice) gets 1 week and 1
  day before, others 1 day before; all-day alerts at 18:00 local, timed ones at the same clock
  time; a timed event during the day (start 08:00 to 21:00) also gets one about an hour before;
  past alerts dropped.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, date, datetime, time, timedelta
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

MAX_AHEAD_DAYS = 365  # a school year; harbor-mac and the executor refuse > 400
TITLE_MAX = 120
EVENT_SECTIONS = ("events", "deadlines", "supplies", "forms", "payments")
APPLIES_OK = ("grade", "schoolwide")
DEFAULT_TIMED_MINUTES = 60
ALLDAY_ALERT_AT = time(18, 0)  # the evening before (and a week before) for all-day events
DAY_START, DAY_END = time(8, 0), time(21, 0)  # a timed event in this window gets the 1-hour alert
SAME_DAY_MINUTES = 60
ALERT_MIN, ALERT_MAX = 15, 21 * 1440  # a model-chosen alert: 15 minutes to 21 days before the start
ALERTS_MAX = 3
QUIET_FROM, QUIET_TO = time(21, 30), time(7, 0)  # no alert fires in these hours (local)
MORNING_AT = time(7, 30)  # a night alert moves here, or to ALLDAY_ALERT_AT the evening before
WEEK, DAY = 7 * 1440, 1440
TARGET = "family"
MATCH_RATIO = 0.82  # SequenceMatcher on the normalized titles
MATCH_JACCARD = 0.6  # or this share of the significant words

_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f  ]")
_URL_RE = re.compile(r"(?i)\b(?:[a-z][a-z0-9+.-]{1,20}://\S*|www\.\S+|mailto:\S+)")
_WORD_RE = re.compile(r"[a-z0-9]+")
_TIME_RE = re.compile(
    r"^\s*(\d{1,2})(?:[:.h](\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?"
    r"(?:\s*(?:-|–|—|to|a|until)\s*(\d{1,2})(?:[:.h](\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?)?\s*$",
    re.I,
)
STOP = frozenset(
    "a an the and or of for to at in on with from by is are be day de la el los las y en del al "
    "para con por un una".split()
)


# ---- text -----------------------------------------------------------------------------------------


def clean_title(text) -> str:
    s = _CTRL_RE.sub(" ", str(text or ""))
    s = _URL_RE.sub("", s).replace("[link]", "")  # school.clean marks links as [link]
    return " ".join(s.split())[:TITLE_MAX]


def normalize(text) -> str:
    """Lower case, no accents, words only (what fuzzy matching compares)."""
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(_WORD_RE.findall(s))


def _words(norm: str, drop: set[str]) -> set[str]:
    return {w for w in norm.split() if w not in STOP and w not in drop and len(w) > 1}


def title_matches(ours: str, theirs: str, child_names: list[str], other_names: list[str]) -> bool:
    """Does an existing event's title mean the same thing for this child? Names are compared apart:
    an event that names another child and not this one never matches; otherwise the titles without
    the names must be close (ratio) or share most significant words (Jaccard, or one inside the
    other)."""
    a, b = normalize(ours), normalize(theirs)
    if not a or not b:
        return False
    mine = {w for n in child_names for w in normalize(n).split()}
    others = {w for n in other_names for w in normalize(n).split()} - mine
    bw = set(b.split())
    if others & bw and not mine & bw:
        return False
    names = mine | others
    a2 = " ".join(w for w in a.split() if w not in names)
    b2 = " ".join(w for w in b.split() if w not in names)
    if a2 and b2 and SequenceMatcher(None, a2, b2).ratio() >= MATCH_RATIO:
        return True
    wa, wb = _words(a2, set()), _words(b2, set())
    if not wa or not wb:
        return False
    inter = len(wa & wb)
    if inter and (wa <= wb or wb <= wa):
        return True
    return inter / len(wa | wb) >= MATCH_JACCARD


# ---- time -----------------------------------------------------------------------------------------


def _hm(h, m, ampm) -> time | None:
    hh, mm = int(h), int(m or 0)
    if ampm:
        p = ampm.lower().replace(".", "")
        if not 1 <= hh <= 12:
            return None
        hh = (hh % 12) + (12 if p.startswith("p") else 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return time(hh, mm)


def parse_time(raw) -> tuple[time | None, time | None]:
    """'09:00', '9:30 AM', '8:15-10:00', '1 pm to 3 pm' -> (start, end); (None, None) = all day."""
    m = _TIME_RE.match(str(raw or ""))
    if not m:
        return None, None
    h1, m1, ap1, h2, m2, ap2 = m.groups()
    if not m1 and not ap1 and not h2:
        return None, None  # a bare number is not a time
    ap1 = ap1 or (ap2 if h2 else None)
    start = _hm(h1, m1, ap1)
    end = _hm(h2, m2, ap2 or ap1) if h2 else None
    return start, end


def when(item: dict, tz: str) -> tuple[str, str, bool, datetime] | None:
    """(start, end, all_day, local start) for an item; None without a valid date."""
    try:
        d = date.fromisoformat(str(item.get("date") or "")[:10])
    except ValueError:
        return None
    z = ZoneInfo(tz)
    st, en = parse_time(item.get("time"))
    if st is None:
        return d.isoformat(), d.isoformat(), True, datetime.combine(d, time(0)).replace(tzinfo=z)
    s = datetime.combine(d, st).replace(tzinfo=z)
    e = datetime.combine(d, en).replace(tzinfo=z) if en is not None else None
    if e is None or e <= s:
        e = s + timedelta(minutes=DEFAULT_TIMED_MINUTES)
    return s.isoformat(), e.isoformat(), False, s


def alarms_for(start_local: datetime, all_day: bool, prep: bool, now: datetime) -> list[int]:
    """Minutes before the start (harbor-mac --alarms), largest first, only those still ahead."""
    if all_day:
        evening = (24 * 60) - (ALLDAY_ALERT_AT.hour * 60 + ALLDAY_ALERT_AT.minute)  # 18:00 day before
        mins = ([WEEK - DAY + evening] if prep else []) + [evening]
    else:
        mins = ([WEEK] if prep else []) + [DAY]
        t = start_local.timetz().replace(tzinfo=None)
        if DAY_START <= t < DAY_END:
            mins.append(SAME_DAY_MINUTES)
    return [m for m in mins if start_local - timedelta(minutes=m) > now]


def _minutes_between(fire: datetime, start: datetime) -> int:
    return int((start.astimezone(UTC) - fire.astimezone(UTC)).total_seconds() // 60)


def _out_of_quiet(fire: datetime, start: datetime) -> datetime:
    """Move an alert out of the quiet hours (local), keeping it before the start: late evening ->
    18:00 that evening; night or early morning -> 07:30 that day, or 18:00 the evening before when
    07:30 would not be at least ALERT_MIN before the start."""
    z = start.tzinfo
    t = fire.timetz().replace(tzinfo=None)
    if t >= QUIET_FROM:
        return datetime.combine(fire.date(), ALLDAY_ALERT_AT).replace(tzinfo=z)
    if t < QUIET_TO:
        morning = datetime.combine(fire.date(), MORNING_AT).replace(tzinfo=z)
        if _minutes_between(morning, start) >= ALERT_MIN:
            return morning
        return datetime.combine(fire.date() - timedelta(days=1), ALLDAY_ALERT_AT).replace(tzinfo=z)
    return fire


def model_alarms(start_local: datetime, chosen, now: datetime) -> list[int]:
    """The schema's `alerts` (minutes before the start, as school.validate_items kept them),
    checked: bounds, quiet hours, past, duplicates, at most ALERTS_MAX. Largest first; [] when
    nothing usable is left (the caller falls back to `alarms_for`)."""
    out: list[int] = []
    for m in chosen if isinstance(chosen, list) else []:
        if isinstance(m, bool) or not isinstance(m, int) or not ALERT_MIN <= m <= ALERT_MAX:
            continue
        # absolute time (UTC), then local: the alert is a duration before the start
        fire = (start_local.astimezone(UTC) - timedelta(minutes=m)).astimezone(start_local.tzinfo)
        fire = _out_of_quiet(fire, start_local)
        mins = _minutes_between(fire, start_local)
        if mins < 1 or fire <= now or mins in out:
            continue
        out.append(mins)
        if len(out) >= ALERTS_MAX:
            break
    return sorted(out, reverse=True)


def choose_alarms(
    start_local: datetime, all_day: bool, prep: bool, chosen, now: datetime
) -> tuple[list[int], str]:
    """(minutes, "model" | "rules"): the model's checked choice, else the fixed rules."""
    picked = model_alarms(start_local, chosen, now)
    if picked:
        return picked, "model"
    return alarms_for(start_local, all_day, prep, now), "rules"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _describe(m: int, all_day: bool, start: datetime | None) -> str:
    if start is None:  # only the minutes: a generic line (an all-day event starts at midnight)
        if all_day:
            start = datetime(2026, 1, 15)
        elif m < 60:
            return f"{_plural(m, 'minute')} before"
        elif m % DAY == 0:
            d = m // DAY
            return f"{_plural(d // 7, 'week')} before" if d % 7 == 0 else f"{_plural(d, 'day')} before"
        elif m < 2 * DAY:
            return f"{_plural(round(m / 60), 'hour')} before"
        else:
            return f"about {round(m / DAY)} days before"
    fire = start - timedelta(minutes=m)
    days = (start.date() - fire.date()).days
    clock = fire.strftime("%H:%M")
    if days == 0:
        if all_day:
            return f"{clock} the same day"
        if m < 60:
            return f"{_plural(m, 'minute')} before"
        return f"{_plural(m // 60, 'hour')} before" if m % 60 == 0 else f"{clock} the same day"
    if days == 1:
        if fire.time() == ALLDAY_ALERT_AT:
            return "the evening before"
        return "1 day before" if not all_day and m == DAY else f"{clock} the day before"
    return f"{_plural(days // 7, 'week')} before" if days % 7 == 0 else f"{_plural(days, 'day')} before"


def _as_start(start, all_day: bool) -> datetime | None:
    if isinstance(start, datetime):
        return start
    try:
        if all_day:
            return datetime.combine(date.fromisoformat(str(start)[:10]), time(0))
        return datetime.fromisoformat(str(start))
    except (TypeError, ValueError):
        return None


def alarm_text(minutes: list[int], all_day: bool, start=None) -> str:
    """The brief's words for the alerts ("1 week before, the evening before", "6 days before",
    "07:30 the same day", "1 hour before"). `start` (the event's start: a datetime or its ISO text,
    the date for an all-day event) makes the words exact; without it they come from the minutes."""
    st = _as_start(start, all_day) if start is not None else None
    out = [_describe(int(m), all_day, st) for m in minutes]
    return ", ".join(out) if out else "no alerts left"


# ---- plan -----------------------------------------------------------------------------------------


def source_ref(issue_url: str, item: dict) -> str:
    return f"{issue_url}#{item.get('cite')}|{item.get('key')}"


def record_key(person: str, scope: str, child: str, src: str) -> str:
    """The record (and harbor action) key: sha256 hex, 64 characters (executor.Ledger's shape)."""
    raw = json.dumps(["school_calendar", person, scope, child, src], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def join_names(names: list[str]) -> str:
    """'A', 'A and B', 'A, B and C'."""
    names = [n for n in names if n]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def group(child: str, display_name: str, mates: list[dict] | None) -> tuple[str, list[str]]:
    """(the record-key subject, the names in the title) for a schoolwide item. Without mates it is
    the child alone (unchanged keys and titles). Sorted, so every mate computes the same."""
    kids = {child: display_name}
    for m in mates or []:
        if isinstance(m, dict) and m.get("child") and m.get("display_name") and m["child"] != child:
            kids[str(m["child"])] = str(m["display_name"])
    if len(kids) == 1:
        return child, [display_name]
    return "schoolwide:" + "+".join(sorted(kids)), sorted(kids.values(), key=lambda n: (n.lower(), n))


def plan(
    items: list[dict],
    *,
    person: str,
    scope: str,
    child: str,
    display_name: str,
    issue_url: str,
    tz: str,
    now: datetime,
    known: list[dict] | None = None,
    mates: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """(events to add, skipped with a reason). `items` are school.validate_items output (cited,
    cleaned); `known` the rows already recorded for this child ({key, date, title}) and, marked
    with `mate` (the mate's slug), the school mates' rows; `mates` the other children at the same
    school ({child, display_name}). Each event carries `names`: the children its title names."""
    events, skipped = [], []
    if not child or not display_name:
        return [], [{"reason": "child unknown"}]
    today = now.astimezone(ZoneInfo(tz)).date()
    known = known or []
    own = [k for k in known if not k.get("mate")]  # grade items dedupe against these only
    own_keys = {k.get("key") for k in own}
    all_keys = {k.get("key") for k in known}
    subject_sw, names_sw = group(child, display_name, mates)
    for it in items or []:
        if not isinstance(it, dict) or it.get("propose") != "calendar_event":
            continue
        base = {"cite": it.get("cite"), "item_key": it.get("key"), "text": str(it.get("text") or "")[:120]}
        if it.get("section") not in EVENT_SECTIONS:
            skipped.append(base | {"reason": "not an event"})
            continue
        if str(it.get("cite") or "").startswith("cal:"):
            skipped.append(base | {"reason": "already in the calendar"})
            continue
        if it.get("applies") not in APPLIES_OK:
            skipped.append(base | {"reason": "not sure it is for this grade"})
            continue
        w = when(it, tz)
        if w is None:
            skipped.append(base | {"reason": "no date"})
            continue
        start, end, all_day, local = w
        d = local.date()
        if not (today <= d <= today + timedelta(days=MAX_AHEAD_DAYS)):
            skipped.append(base | {"reason": "date out of range"})
            continue
        joint = it.get("applies") == "schoolwide" and len(names_sw) > 1
        names = names_sw if joint else [display_name]
        prefix = join_names(names)
        title = clean_title(f"{prefix}: {it.get('text')}")
        if len(title) <= len(prefix) + 2:
            skipped.append(base | {"reason": "no title"})
            continue
        src = source_ref(issue_url, it)
        key = record_key(person, scope, subject_sw if joint else child, src)
        rows, keys = (known, all_keys) if joint else (own, own_keys)
        if key in keys or any(e["key"] == key for e in events):
            skipped.append(base | {"reason": "already added", "key": key})
            continue
        dup = next(
            (
                k
                for k in rows
                if k.get("date") == d.isoformat()
                and title_matches(title, str(k.get("title") or ""), names, [])
            ),
            None,
        )
        if dup is not None:
            skipped.append(base | {"reason": "already added", "key": dup.get("key")})
            continue
        prep = it.get("prep") is True
        # only the schema field `alerts` (validate_items kept the integers), never the text (T3)
        alarms, alarm_source = choose_alarms(local, all_day, prep, it.get("alerts"), now)
        events.append(
            {
                "key": key,
                "source_ref": src,
                "cite": it.get("cite"),
                "item_key": it.get("key"),
                "title": title,
                "names": list(names),
                "date": d.isoformat(),
                "start": start,
                "end": end,
                "all_day": all_day,
                "prep": prep,
                "alarms": alarms,
                "alarm_source": alarm_source,
                "target": TARGET,
            }
        )
    return events, skipped


def notes_for(ev: dict) -> str:
    """Fixed code text only (the family-write rule: no text from mail or pages in notes)."""
    c = str(ev.get("cite") or "")
    where = f"page {c[1:]}" if re.fullmatch(r"p\d{1,3}", c) else "school mail"
    return f"Added by Agent Harbor from the school newsletter ({where})."
