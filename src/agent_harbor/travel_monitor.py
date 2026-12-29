"""Flight status monitor and fare watches, pure code (task 0113 S2; handoff 2026-10-29 section 5
item 5 S2, v0.7 "flight-price alerts"). No I/O and no model here.

- Status: a booked flight is polled from 24 h before departure (STATUS_FROM_H) until it lands,
  bounded: every STATUS_EVERY_MIN (STATUS_CLOSE_EVERY_MIN in the last 3 h), at most
  MAX_STATUS_CHECKS per segment. Sources: airline mail (headers, code only) and a public flight
  status page read through the browser contract (`browser.api`). Page text is T3: only the
  patterns below are read from it (status words, a gate, a delay in minutes); nothing else is kept.
- Fares: once a day per watch, a public fare search page through the browser contract; the
  lowest price on the page is the observation. Alert on a drop of `drop_pct` (default 10) or more
  against the previous observation, or when the price goes below his target. Never books or pays:
  the browser is only opened and read.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote

STATUS_FROM_H = 24
STATUS_EVERY_MIN = 60
STATUS_CLOSE_EVERY_MIN = 20  # within 3 h of departure
STATUS_UNTIL_AFTER_H = 6  # stop polling this long after departure when no arrival is known
MAX_STATUS_CHECKS = 30
DELAY_SIGNAL_MIN = 15
FARE_EVERY_H = 24
MIN_PRICE = 20.0  # anything cheaper on a fare page is not a fare (fees, ads)
MAX_PRICE = 20000.0

STATUS_URL = "https://www.flightaware.com/live/flight/{carrier}{number}"
FARE_URL = "https://www.google.com/travel/flights?hl=en&curr={currency}&q={query}"


def status_url(carrier: str, number: str) -> str:
    return STATUS_URL.format(carrier=quote(str(carrier).upper()), number=quote(str(number)))


def fare_url(w: dict) -> str:
    """Public fare search for a watch row (origin, destination, depart_from, return_from, currency)."""
    q = f"Flights from {w['origin']} to {w['destination']} on {w['depart_from']}"
    if w.get("return_from"):
        q += f" returning {w['return_from']}"
    q += " one way" if not w.get("return_from") else ""
    return FARE_URL.format(currency=quote(str(w.get("currency") or "USD")), query=quote(q))


def _parse(s) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo is not None else d.replace(tzinfo=UTC)


def status_due(seg: dict, now: datetime) -> bool:
    """Bounded polling for one segment row (depart_at, arrive_at, status, last_status_check_at,
    status_detail['checks'])."""
    dep = _parse(seg.get("depart_at"))
    if dep is None or seg.get("status") in ("cancelled", "arrived"):
        return False
    end = _parse(seg.get("arrive_at")) or dep + timedelta(hours=STATUS_UNTIL_AFTER_H)
    if not (dep - timedelta(hours=STATUS_FROM_H) <= now <= end):
        return False
    detail = seg.get("status_detail") if isinstance(seg.get("status_detail"), dict) else {}
    if int(detail.get("checks") or 0) >= MAX_STATUS_CHECKS:
        return False
    last = _parse(seg.get("last_status_check_at"))
    every = STATUS_CLOSE_EVERY_MIN if dep - now <= timedelta(hours=3) else STATUS_EVERY_MIN
    return last is None or now - last >= timedelta(minutes=every)


# ---- flight status from page text or a mail subject (T3: patterns only) ------------------------------

_CANCEL = re.compile(r"(?i)\b(cancel(l)?ed|cancelado|cancelada)\b")
_DIVERT = re.compile(r"(?i)\bdiverted\b")
_LANDED = re.compile(r"(?i)\b(landed|arrived)\b")
_DEPARTED = re.compile(r"(?i)\b(departed|en route|in air|airborne)\b")
_DELAY = re.compile(
    r"(?i)\bdelay(?:ed)?\b(?:\s+by)?\s*(?:(\d{1,2})\s*h(?:ours?|rs?)?)?\s*(?:(\d{1,3})\s*m(?:in(?:utes?)?)?)?"
)
_RETRASO = re.compile(r"(?i)\bretras(?:ado|o)\b")
_GATE = re.compile(r"(?i)\bgate\s*(?:change[ds]?\s*(?:to)?\s*)?:?\s*([A-Z]?\d{1,3}[A-Z]?)\b")
_ONTIME = re.compile(r"(?i)\b(on time|scheduled|a tiempo)\b")


def parse_status(text: str) -> dict:
    """{"status": scheduled|delayed|cancelled|departed|arrived|None, "delay_min", "gate"} from page
    text or a subject line. Only these fields leave the page; the rest is dropped."""
    t = " ".join(str(text or "").split())[:20000]
    out: dict = {"status": None, "delay_min": None, "gate": None}
    g = _GATE.search(t)
    if g:
        out["gate"] = g.group(1).upper()[:6]
    if _CANCEL.search(t):
        out["status"] = "cancelled"
        return out
    if _LANDED.search(t) or _DIVERT.search(t):
        out["status"] = "arrived"
        return out
    if _DEPARTED.search(t):
        out["status"] = "departed"
        return out
    d = _DELAY.search(t)
    if d or _RETRASO.search(t):
        mins = None
        if d and (d.group(1) or d.group(2)):
            mins = int(d.group(1) or 0) * 60 + int(d.group(2) or 0)
        out.update(status="delayed", delay_min=mins)
        return out
    if _ONTIME.search(t):
        out["status"] = "scheduled"
    return out


def status_change(old_status: str, old_detail: dict, new: dict) -> list[tuple[str, str]]:
    """What is worth a signal: [(category, words)]. Cancelled, a delay of DELAY_SIGNAL_MIN or more
    (or a longer one than before), a gate change."""
    out: list[tuple[str, str]] = []
    st = new.get("status")
    if st == "cancelled" and old_status != "cancelled":
        out.append(("travel:cancelled", "cancelled"))
        return out
    if st == "delayed":
        mins = new.get("delay_min")
        before = old_detail.get("delay_min") if isinstance(old_detail, dict) else None
        if old_status != "delayed" or (mins and (before is None or mins >= int(before) + DELAY_SIGNAL_MIN)):
            if mins is None or mins >= DELAY_SIGNAL_MIN:
                out.append(("travel:delay", f"delayed {mins} min" if mins else "delayed"))
    gate, old_gate = new.get("gate"), (old_detail or {}).get("gate")
    if gate and old_gate and gate != old_gate:
        out.append(("travel:gate", f"gate changed to {gate}"))
    return out


# ---- fares ------------------------------------------------------------------------------------------

_PRICE = re.compile(r"(?:US\$|USD\s?|\$)\s?(\d{1,3}(?:,\d{3})+|\d{2,5})(?:\.(\d{2}))?(?!\d)")


_FEE = re.compile(r"(?i)\b(fees?|tax(es)?|bags?|baggage|seats?|carry-on|upgrade)\b")


def lowest_price(text: str) -> float | None:
    """The lowest plausible fare on a search page (T3 text, a number only)."""
    best = None
    text = str(text or "")[:200000]
    for m in _PRICE.finditer(text):
        near = text[max(0, m.start() - 15) : m.end() + 6]
        if _FEE.search(near):
            continue  # a bag, seat or tax amount next to the fares is not a fare
        try:
            v = float(m.group(1).replace(",", "")) + (int(m.group(2)) / 100 if m.group(2) else 0)
        except ValueError:
            continue
        if MIN_PRICE <= v <= MAX_PRICE and (best is None or v < best):
            best = v
    return best


def fare_alert(price: float, previous: float | None, target: float | None, drop_pct: float) -> str | None:
    """'below_target' (the price went under his target), 'drop' (down drop_pct % or more since the
    previous observation) or None. 9 % is no alert at the default 10."""
    if price is None:
        return None
    if target is not None and price < float(target) and (previous is None or previous >= float(target)):
        return "below_target"
    if previous and previous > 0:
        pct = (previous - price) / previous * 100.0
        if pct >= float(drop_pct) - 1e-9:
            return "drop"
    return None


def fare_due(w: dict, now: datetime) -> bool:
    last = _parse(w.get("last_checked_at"))
    return w.get("status") == "active" and (last is None or now - last >= timedelta(hours=FARE_EVERY_H - 1))


def fare_expired(w: dict, today: date) -> bool:
    end = w.get("depart_to") or w.get("depart_from")
    try:
        return date.fromisoformat(str(end)[:10]) < today
    except ValueError:
        return False
