"""Budget guard for the direct API fast path (task 0136, WP7; chat experience design 7.3).

The Anthropic API key may be shared with other programs, so a Console limit may not fit. This guard
caps only what the bot itself spends through the API, and the only dollar budget in Agent Harbor (task
0143b, the owner 2026-11-16: no other caps anywhere; Claude Code / `claude -p` runs on his
subscription are ledger rows with cost_kind='notional' and never count here):

- month-to-date REAL spend (ledger rows `cost_kind='real'`, month in his time zone) against the
  setting `budget.api_monthly_usd` (default 100);
- >= 80 %: one Pushover (Claude app), once per crossing, never a chat message;
- >= 100 %: one Pushover, and `allows_fast_path()` is False: new turns go to the CLI path until
  the month changes or he raises the budget. The turn in progress finishes. A budget of 0 means
  "no API spending": the fast path stays off.

Fail closed: when the spend cannot be read (DB or API error, nothing cached) the fast path is not
allowed. The CLI path costs nothing extra (subscription), so failing closed is cheap.

QUERY API for WP6:
- coordinator side: `status(db)` -> BudgetStatus;
- chat lane (worker side): `BudgetGuard(fetch)` with `fetch = UsageClient(...).budget` (GET
  /v1/usage/budget), cached 60 s: `guard.allows_fast_path()`.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_harbor.db.repository import iso

log = logging.getLogger("agent_harbor.usage.budget")

PERSON = "owner"
SCOPE = "personal:owner"
BUDGET_KEY = "budget.api_monthly_usd"
CREDIT_KEY = "budget.api_monthly_credit_usd"
DEFAULT_API_MONTHLY_USD = 100  # the ONLY dollar guard: direct API spend per month (task 0143b)
DEFAULT_CREDIT_USD = 100
WARN_FRACTION = 0.8
CACHE_S = 60.0
LEVELS = ("ok", "warn", "over")
RETRY_S = 600.0
_LAST_FAILED: dict[tuple[str, str], float] = {}


@dataclass(frozen=True)
class BudgetStatus:
    month: str  # 'YYYY-MM' in his zone
    tz: str
    spent_usd: float  # month-to-date real spend (ledger estimate; the Console is the truth)
    budget_usd: float
    credit_usd: float
    fraction: float  # spent / budget (1.0+ when over; 1.0 when the budget is 0)
    level: str  # ok | warn | over
    fast_path_allowed: bool
    projected_usd: float  # straight-line projection to the month end
    month_start_utc: str
    month_end_utc: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> BudgetStatus:
        return cls(**{k: d[k] for k in cls.__dataclass_fields__})

    @classmethod
    def closed(cls, reason: str = "unknown") -> BudgetStatus:
        """Fail-closed status: nothing known, fast path off."""
        return cls("", "UTC", 0.0, 0.0, 0.0, 1.0, "over", False, 0.0, "", "")


# ---- settings -----------------------------------------------------------------------------------


def _setting(db, key: str, default: float) -> float:
    from agent_harbor.awareness import settings as S

    try:
        v = S.effective(db, PERSON, SCOPE, key)
    except Exception:  # noqa: BLE001 - unregistered/unreadable: the default
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(default)
    return f if f >= 0 else float(default)


def his_tz(db) -> str:
    from agent_harbor.awareness import settings as S
    from agent_harbor.engine.jobs import local_tz_name

    try:
        return S.timezone(db, PERSON, SCOPE, local_tz_name())
    except Exception:  # noqa: BLE001
        return local_tz_name()


def month_bounds(now: datetime, tz: str) -> tuple[str, datetime, datetime]:
    """('YYYY-MM', start UTC, end UTC) of the month containing `now` in zone `tz`."""
    z = ZoneInfo(tz)
    loc = now.astimezone(z)
    start = loc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (start + timedelta(days=32)).replace(day=1)
    # replace() keeps the wall clock; re-localise so DST changes inside the month are right
    start = datetime(start.year, start.month, 1, tzinfo=z)
    nxt = datetime(nxt.year, nxt.month, 1, tzinfo=z)
    return f"{start.year:04d}-{start.month:02d}", start.astimezone(UTC), nxt.astimezone(UTC)


def real_spend(db, start_utc: datetime, end_utc: datetime) -> float:
    row = db.one(
        "SELECT COALESCE(SUM(cost_usd), 0) s FROM llm_call WHERE cost_kind='real' AND ts >= ? AND ts < ?",
        (iso(start_utc), iso(end_utc)),
    )
    return float(row["s"] or 0.0)


def status(db, now: datetime | None = None) -> BudgetStatus:
    """The guard's view right now (coordinator side; raises on a DB error, callers fail closed)."""
    now = now or db.clock()
    tz = his_tz(db)
    month, start, end = month_bounds(now, tz)
    spent = round(real_spend(db, start, end), 6)
    budget = _setting(db, BUDGET_KEY, DEFAULT_API_MONTHLY_USD)
    credit = _setting(db, CREDIT_KEY, DEFAULT_CREDIT_USD)
    if budget <= 0:
        fraction, level = 1.0, "over"
    else:
        fraction = spent / budget
        level = "over" if fraction >= 1.0 else "warn" if fraction >= WARN_FRACTION else "ok"
    elapsed = max((now - start).total_seconds(), 3600.0)  # at least an hour: no wild day-1 numbers
    total = (end - start).total_seconds()
    projected = round(spent * total / elapsed, 2) if now < end else spent
    return BudgetStatus(
        month=month,
        tz=tz,
        spent_usd=spent,
        budget_usd=budget,
        credit_usd=credit,
        fraction=round(fraction, 4),
        level=level,
        fast_path_allowed=level != "over",
        projected_usd=projected,
        month_start_utc=iso(start),
        month_end_utc=iso(end),
    )


class BudgetGuard:
    """What WP6 asks before each fast-path turn. `fetch()` returns a BudgetStatus or its dict
    (coordinator: `lambda: status(db)`; chat lane: `UsageClient.budget`). Cached `ttl` seconds;
    a failed fetch keeps the last good value for at most 5 minutes, then fails closed."""

    STALE_S = 300.0

    def __init__(self, fetch: Callable[[], BudgetStatus | dict], ttl: float = CACHE_S, clock=time.monotonic):
        self._fetch = fetch
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._value: BudgetStatus | None = None
        self._at = -1e18

    @classmethod
    def for_db(cls, db, **kw) -> BudgetGuard:
        return cls(lambda: status(db), **kw)

    def status(self) -> BudgetStatus:
        with self._lock:
            now = self._clock()
            if self._value is not None and now - self._at < self._ttl:
                return self._value
            try:
                v = self._fetch()
                v = v if isinstance(v, BudgetStatus) else BudgetStatus.from_dict(v)
            except Exception as e:  # noqa: BLE001 - fail closed below
                log.warning("budget guard: spend unreadable (%s)", type(e).__name__)
                if self._value is not None and now - self._at < self.STALE_S:
                    return self._value
                return BudgetStatus.closed()
            self._value, self._at = v, now
            return v

    def allows_fast_path(self) -> bool:
        return self.status().fast_path_allowed

    def invalidate(self) -> None:
        with self._lock:
            self._at = -1e18


# ---- alerts (coordinator, in a thread: Pushover is blocking HTTPS) ---------------------------------


def _alert_text(st: BudgetStatus, level: str) -> tuple[str, str]:
    spent, budget = f"${st.spent_usd:.2f}", f"${st.budget_usd:.0f}"
    if level == "over":
        return (
            "Agent Harbor API budget reached",
            f"Shelly's API spend this month is {spent} of {budget}. Fast replies are paused; chat "
            f"keeps working on the slower subscription path until next month or until you raise "
            f"the budget (/settings set {BUDGET_KEY} <usd>). The API key is shared and has no "
            f"Console limit.",
        )
    return (
        "Agent Harbor API budget at 80%",
        f"Shelly's API spend this month is {spent} of {budget} "
        f"(projected {'$%.0f' % st.projected_usd} by month end). At 100% fast replies pause "
        f"and chat uses the subscription path.",
    )


def check_alerts(
    db,
    cred_paths: tuple[Path, ...],
    now: datetime | None = None,
    sender=None,
) -> list[str]:
    """Blocking. Send the 80 % / 100 % Pushover at most once per crossing per month. Returns the
    levels sent. Re-arms when the fraction drops back under a line (he raised the budget).
    `cred_paths`: KEY=VALUE files tried in order (the Claude app's first)."""
    from agent_harbor import incidents

    sender = sender or incidents.send_pushover
    st = status(db, now)
    row = db.one("SELECT * FROM budget_state WHERE month=?", (st.month,))
    a80 = row["alerted_80_at"] if row else None
    r100 = row["reached_100_at"] if row else None
    with db.tx() as c:
        c.execute("INSERT OR IGNORE INTO budget_state (month) VALUES (?)", (st.month,))
        if st.level == "ok" and (a80 or r100):  # budget raised: both lines armed again
            c.execute(
                "UPDATE budget_state SET alerted_80_at=NULL, reached_100_at=NULL WHERE month=?", (st.month,)
            )
            a80 = r100 = None
        elif st.level == "warn" and r100:
            c.execute("UPDATE budget_state SET reached_100_at=NULL WHERE month=?", (st.month,))
            r100 = None
    due = None
    if st.level == "over" and not r100:
        due = "over"
    elif st.level == "warn" and not a80:
        due = "warn"
    if due is None:
        return []
    # a failed send is retried at most every RETRY_S (no log or audit flood every round)
    key = (st.month, due)
    mono = time.monotonic()
    if mono - _LAST_FAILED.get(key, -1e18) < RETRY_S:
        return []
    creds = None
    for p in cred_paths:
        creds = incidents.pushover_credentials(p)
        if creds is not None:
            break
    title, msg = _alert_text(st, due)
    ok = False
    if creds is None:
        log.warning("budget %s: no Pushover credentials; alert not sent (will retry)", due)
    else:
        try:
            ok = bool(sender(creds, title, msg, 1 if due == "over" else 0))
        except Exception as e:  # noqa: BLE001
            log.warning("budget %s: Pushover failed (%s)", due, type(e).__name__)
    db.audit(
        "coordinator",
        "usage.budget_alert",
        "ok" if ok else "error",
        entity=f"budget:{st.month}",
        metadata={"level": due, "spent_usd": st.spent_usd, "budget_usd": st.budget_usd},
    )
    if not ok:
        _LAST_FAILED[key] = mono
        return []
    _LAST_FAILED.pop(key, None)
    with db.tx() as c:
        if due == "over":  # crossing 100 % also covers the 80 % line (one message, not two)
            c.execute(
                "UPDATE budget_state SET reached_100_at=?, alerted_80_at=COALESCE(alerted_80_at, ?)"
                " WHERE month=?",
                (db.now(), db.now(), st.month),
            )
        else:
            c.execute("UPDATE budget_state SET alerted_80_at=? WHERE month=?", (db.now(), st.month))
    return [due]
