"""Read-only calendar and reminders reads through the installed `harbor-mac` helper (task 0077 P1;
used by A2b data map, A8 calendar and reminders watchers, A9 trackers).

WORKER SIDE ONLY. EventKit is TCC-protected: only the worker LaunchAgent (the right TCC context)
calls the helper. The coordinator never imports this module (CLAUDE.md Rule 1; a test checks).

Helper argument shapes (tools/harbor-mac/Sources/main.swift, 1.3.1), each as JSON on stdin with
`--input -`:
    cal calendars                                   -> {"calendars": [calJSON]}
    cal events  {from, to[, calendar]}              -> {"events": [eventJSON], "truncated"}
                (range <= 366 days, at most 500 events per call)
    rem lists                                       -> {"lists": [calJSON]}
    rem list    {list[, include-completed]}         -> {"reminders": [reminderJSON], "truncated"}

`cal_events` reads in 31-day chunks (each call 20 s timeout) so no chunk hits the 500-event cap
for a normal calendar, and merges them (an event crossing a chunk border is returned once).
Output is normalized to plain dicts with fixed keys (below); text fields are capped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from agent_harbor.worker.engine_email import HarborMac

CHUNK_DAYS = 31
CALL_TIMEOUT_S = 20.0
MAX_RANGE_DAYS = 800  # 30 days back + 365 ahead fits easily; a bigger request is a bug
DEFAULT_HELPER = Path.home() / "agent-harbor" / "libexec" / "harbor-mac"

EVENT_KEYS = (
    "id",
    "calendar",
    "calendar_id",
    "title",
    "start",
    "end",
    "all_day",
    "location",
    "notes",
    "url",
    "has_attendees",
)
CALENDAR_KEYS = ("id", "title", "source", "writable", "target")
REMINDER_KEYS = ("id", "list", "title", "notes", "due", "completed", "completion_date", "priority", "url")
_TEXT_CAP = {"title": 300, "notes": 2000, "location": 300, "calendar": 200, "list": 200, "source": 100}


class MacReadError(RuntimeError):
    def __init__(self, cmd: str, code: int, error: str):
        super().__init__(f"harbor-mac {cmd}: {error} (exit {code})")
        self.cmd, self.code, self.error = cmd, code, error


@dataclass
class EventsResult:
    events: list[dict] = field(default_factory=list)
    chunks: int = 0
    truncated: bool = False  # some chunk returned the helper's maximum (500): events may be missing


def _norm(obj: dict, keys: tuple[str, ...]) -> dict:
    out = {}
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and k in _TEXT_CAP:
            v = v[: _TEXT_CAP[k]]
        out[k] = v
    return out


def _helper(helper) -> HarborMac:
    if isinstance(helper, HarborMac):
        return helper
    return HarborMac(helper or DEFAULT_HELPER, timeout_s=CALL_TIMEOUT_S)


def _call(h: HarborMac, group: str, cmd: str, params: dict) -> dict:
    res = h.call(group, cmd, params)
    data = res.data if isinstance(res.data, dict) else {}
    if res.code != 0 or data.get("ok") is False:
        raise MacReadError(f"{group} {cmd}", int(res.code), str(data.get("error") or "failed")[:200])
    return data


def _as_dt(d) -> datetime:
    if isinstance(d, datetime):
        return d if d.tzinfo else d.astimezone()
    if isinstance(d, date):
        return datetime.combine(d, time.min).astimezone()
    raise TypeError("start and end must be dates or datetimes")


def cal_calendars(helper=None) -> list[dict]:
    data = _call(_helper(helper), "cal", "calendars", {})
    return [_norm(c, CALENDAR_KEYS) for c in data.get("calendars") or [] if isinstance(c, dict)]


def cal_events(
    helper=None, start=None, end=None, *, calendar: str | None = None, chunk_days: int = CHUNK_DAYS
) -> EventsResult:
    """Events from `start` to `end` (dates or datetimes; dates are local midnight), every calendar
    or one (`calendar`: title or calendarIdentifier). Raises MacReadError on the first failed chunk
    (no partial answer that could look complete)."""
    s, e = _as_dt(start), _as_dt(end)
    if e <= s:
        raise ValueError("end must be after start")
    if (e - s).days > MAX_RANGE_DAYS:
        raise ValueError(f"range longer than {MAX_RANGE_DAYS} days")
    h = _helper(helper)
    out = EventsResult()
    seen: set[tuple] = set()
    cur = s
    while cur < e:
        nxt = min(cur + timedelta(days=chunk_days), e)
        params = {"from": cur.isoformat(timespec="seconds"), "to": nxt.isoformat(timespec="seconds")}
        if calendar:
            params["calendar"] = calendar
        data = _call(h, "cal", "events", params)
        out.chunks += 1
        out.truncated = out.truncated or bool(data.get("truncated"))
        for ev in data.get("events") or []:
            if not isinstance(ev, dict):
                continue
            key = (ev.get("id"), ev.get("start"))
            if key in seen:  # an event crossing the chunk border comes back in both chunks
                continue
            seen.add(key)
            out.events.append(_norm(ev, EVENT_KEYS))
        cur = nxt
    out.events.sort(key=lambda x: (str(x.get("start") or ""), str(x.get("id") or "")))
    return out


def rem_lists(helper=None) -> list[dict]:
    data = _call(_helper(helper), "rem", "lists", {})
    return [_norm(c, CALENDAR_KEYS) for c in data.get("lists") or [] if isinstance(c, dict)]


def rem_list(helper=None, list_name: str = "", *, include_completed: bool = False) -> tuple[list[dict], bool]:
    """Reminders of one list (title or identifier). Returns (reminders, truncated)."""
    if not isinstance(list_name, str) or not list_name.strip():
        raise ValueError("list name is required")
    params: dict = {"list": list_name}
    if include_completed:
        params["include-completed"] = True
    data = _call(_helper(helper), "rem", "list", params)
    items = [_norm(r, REMINDER_KEYS) for r in data.get("reminders") or [] if isinstance(r, dict)]
    return items, bool(data.get("truncated"))
