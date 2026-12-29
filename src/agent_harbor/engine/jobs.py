"""Engine jobs: schedules, slots and the job limits (the design notes, 2.3, 2.4, decision 10).

Pure code: no database, no I/O, no processes. Every function takes the time it needs as an
argument so the scheduler and the tests control the clock.

Schedules (the `job.schedule` column), read in the job's IANA time zone (`job.tz`):

    at 2026-11-08T09:00           one time (local time in tz; a trailing Z or offset = absolute)
    every 30m                     interval: s, m, h or d; slots are anchor_at + k * interval
    cron 0 16 * * 4               5-field cron: minute hour day-of-month month day-of-week
                                  (*, n, a-b, lists, /step; day-of-week 0-7, 0 and 7 = Sunday;
                                  day-of-month and day-of-week both restricted = either matches)

A **slot** is the nominal time of a run (UTC). It is the uniqueness key of `job_run`, so the
random 0-4 min offset (PA 2.4) is added only to the firing time (`next_run_at`), never to the slot.
"""

from __future__ import annotations

import json
import os
import random
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

KINDS = ("watch", "run", "remind", "wake")
STATUSES = ("active", "paused", "failing", "cancelled", "done")
CATCH_UP = ("once", "skip")
OWNER_CREATOR = "owner"  # the human owner; never limited (decision 16: his changes apply at once)

MAX_OFFSET_S = 240  # PA 2.4: a fixed random offset of 0-4 min per job
FAILING_AFTER = 3  # PA 2.4: 3 failed runs in a row -> 'failing'
# task 0127: the statuses that FIRE. 'failing' means stopped (PA 2.4) for every scheduler: the engine
# (EngineStore.due_jobs) and the awareness hooks that fire their own jobs (messages_watch, calendar,
# trackers). A job must not keep firing while 'failing'. Resume = /job <n> resume.
FIRES = ("active",)

# ---- job limits for agent-created jobs (PA decision 10) -----------------------------------------
WATCH_SOURCES = ("mail", "web", "calendar", "reminders", "folder", "messages")  # messages: task 0106 (M1)
MIN_INTERVAL_S = {
    "web": 6 * 3600,  # decision 10: web checks no more often than every 6 h
    "mail": 5 * 60,  # decision 10: email no more often than every 5 min
    "messages": 3 * 60,  # task 0106 (M1): text messages probe (plain code), messages design 3.3
}
DEFAULT_WATCH_MIN_S = 5 * 60  # other watch sources: as often as email at most
# Assumption (night 1, recorded in PROGRESS): a scheduled Claude run created by an agent no more
# often than hourly. Decision 10 names no figure; beyond it she asks, like every other limit.
AGENT_RUN_MIN_S = 3600
ABSOLUTE_MIN_S = 60  # nobody (the owner included) schedules faster than two scheduler ticks
# decision 10: "no logins, no third-party contact". A job config naming any of these is refused.
LOGIN_KEYS = frozenset({"login", "username", "password", "credentials", "credential", "op_item", "cookie"})
CONTACT_KEYS = frozenset(
    {"contact", "send_to", "to", "cc", "bcc", "recipients", "recipient", "email_to", "phone", "sms"}
)

_IDENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_SCOPE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}(:[a-z0-9*][a-z0-9_-]{0,39})?")
_EVERY_RE = re.compile(r"every\s+([1-9][0-9]{0,6})\s*([smhd])")
_UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400}


class ScheduleError(ValueError):
    """The schedule text cannot be parsed or never fires."""


class JobLimitExceeded(ValueError):
    """An agent asked for a job beyond decision 10's limits: she must ask the owner instead."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def check_ident(name: str, value: str) -> str:
    """caller / owner / creator: short lowercase names, never free text from a model."""
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value):
        raise ValueError(f"{name} must match {_IDENT_RE.pattern}")
    return value


def check_scope(value: str) -> str:
    if not isinstance(value, str) or not _SCOPE_RE.fullmatch(value):
        raise ValueError("scope must look like 'personal:owner' or 'family:shared'")
    return value


def local_tz_name() -> str:
    """The machine's IANA zone (PA 10: the mini's local zone unless the owner sets one): $TZ, else
    the /etc/localtime link (macOS: /var/db/timezone/zoneinfo/<Area/City>), else UTC. Called when
    a job is created, never in the tick."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if tz:
        try:
            ZoneInfo(tz)
            return tz
        except (ZoneInfoNotFoundError, ValueError):
            pass
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return "UTC"
    name = target.split("zoneinfo/", 1)[-1] if "zoneinfo/" in target else ""
    try:
        ZoneInfo(name)
        return name
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC"


def zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ScheduleError(f"unknown time zone {tz!r}") from e


# ---- cron ---------------------------------------------------------------------------------------


def _cron_field(text: str, lo: int, hi: int) -> frozenset[int]:
    out: set[int] = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) < 1:
                raise ScheduleError(f"bad step in {text!r}")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                raise ScheduleError(f"bad range in {text!r}")
            a, b = int(x), int(y)
        elif part.isdigit():
            a = b = int(part)
            if step > 1:  # "5/15" = from 5 to the top
                b = hi
        else:
            raise ScheduleError(f"bad cron field {text!r}")
        if not (lo <= a <= b <= hi):
            raise ScheduleError(f"cron field {text!r} out of range {lo}-{hi}")
        out.update(range(a, b + 1, step))
    return frozenset(out)


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]  # 0 = Sunday
    dom_any: bool
    dow_any: bool

    @classmethod
    def parse(cls, text: str) -> Cron:
        f = text.split()
        if len(f) != 5:
            raise ScheduleError("cron needs 5 fields: minute hour day-of-month month day-of-week")
        dows = _cron_field(f[4], 0, 7)
        return cls(
            _cron_field(f[0], 0, 59),
            _cron_field(f[1], 0, 23),
            _cron_field(f[2], 1, 31),
            _cron_field(f[3], 1, 12),
            frozenset(d % 7 for d in dows),
            f[2] == "*",
            f[4] == "*",
        )

    def day_ok(self, d: datetime) -> bool:
        dom = d.day in self.days
        dow = (d.weekday() + 1) % 7 in self.dows
        if self.dom_any or self.dow_any:  # classic cron: both restricted = either matches
            return dom and dow
        return dom or dow


# ---- schedules ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Schedule:
    """A parsed schedule. All inputs and outputs are aware UTC datetimes."""

    text: str
    tz: ZoneInfo
    at: datetime | None = None
    every_s: int | None = None
    anchor: datetime | None = None
    cron: Cron | None = None
    _cache: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def one_time(self) -> bool:
        return self.at is not None

    def next_after(self, t: datetime) -> datetime | None:
        """The first slot strictly after t, or None when there is none (a past one-time job)."""
        if self.at is not None:
            return self.at if self.at > t else None
        if self.every_s is not None:
            assert self.anchor is not None
            if t < self.anchor:
                return self.anchor
            k = int((t - self.anchor).total_seconds() // self.every_s) + 1
            return self.anchor + timedelta(seconds=k * self.every_s)
        return self._cron_next(t)

    def last_at_or_before(self, t: datetime, start: datetime) -> datetime:
        """The latest slot in [start, t], given that start is a slot <= t (catch-up after downtime)."""
        if self.every_s is not None and self.anchor is not None:
            k = int((t - self.anchor).total_seconds() // self.every_s)
            return max(start, self.anchor + timedelta(seconds=k * self.every_s))
        cur = start
        for _ in range(100_000):  # bounded: a minutely cron over ~2 months of downtime
            nxt = self.next_after(cur)
            if nxt is None or nxt > t:
                return cur
            cur = nxt
        return cur

    def min_gap_s(self) -> float | None:
        """Shortest time between two runs (None for one-time jobs). Used by the job limits."""
        if self.at is not None:
            return None
        if self.every_s is not None:
            return float(self.every_s)
        if "gap" not in self._cache:
            t = datetime(2027, 1, 1, tzinfo=UTC)
            prev, gaps = self.next_after(t), []
            for _ in range(400):  # enough samples for every pattern a person writes
                assert prev is not None
                nxt = self.next_after(prev)
                assert nxt is not None
                gaps.append((nxt - prev).total_seconds())
                prev = nxt
            self._cache["gap"] = min(gaps)
        return self._cache["gap"]

    def _cron_next(self, t: datetime) -> datetime:
        c = self.cron
        assert c is not None
        # Walk local wall-clock time, skipping whole months / days / hours that cannot match.
        loc = t.astimezone(self.tz).replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
        limit = loc + timedelta(days=5 * 366)
        while loc < limit:
            if loc.month not in c.months:
                y, m = (loc.year + 1, 1) if loc.month == 12 else (loc.year, loc.month + 1)
                loc = datetime(y, m, 1)
                continue
            if not c.day_ok(loc):
                loc = datetime(loc.year, loc.month, loc.day) + timedelta(days=1)
                continue
            if loc.hour not in c.hours:
                loc = loc.replace(minute=0) + timedelta(hours=1)
                continue
            if loc.minute not in c.minutes:
                loc += timedelta(minutes=1)
                continue
            # DST: fold=0 picks the first of a repeated hour; a time in a spring-forward gap maps
            # to the instant just after the gap. A result not after t (repeated hour) is skipped.
            out = loc.replace(tzinfo=self.tz).astimezone(UTC)
            if out > t:
                return out
            loc += timedelta(minutes=1)
        raise ScheduleError(f"cron {self.text!r} never fires")


def parse_schedule(text: str, tz: str, anchor: datetime | None = None) -> Schedule:
    z = zone(tz)
    s = " ".join(str(text).strip().split())
    low = s.lower()
    if low.startswith("at "):
        raw = s[3:].strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as e:
            raise ScheduleError(f"bad time {raw!r}") from e
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=z)
        return Schedule(s, z, at=dt.astimezone(UTC))
    m = _EVERY_RE.fullmatch(low)
    if m:
        every = int(m.group(1)) * _UNIT_S[m.group(2)]
        if anchor is None:
            raise ScheduleError("an interval schedule needs an anchor time")
        return Schedule(s, z, every_s=every, anchor=anchor.astimezone(UTC))
    if low.startswith("cron "):
        sch = Schedule(s, z, cron=Cron.parse(s[5:]))
        sch.next_after(datetime(2027, 1, 1, tzinfo=UTC))  # raises when it can never fire
        return sch
    raise ScheduleError("schedule must be 'at <time>', 'every <n><s|m|h|d>' or 'cron <5 fields>'")


def job_schedule(job) -> Schedule:
    """The parsed schedule of a `job` row."""
    from agent_harbor.db.repository import parse_iso

    return parse_schedule(job["schedule"], job["tz"], parse_iso(job["anchor_at"]))


def default_grace_s(kind: str, sched: Schedule) -> int | None:
    """How late a missed slot may still be caught up with catch_up='once' (PA 2.3).

    watch: always (watchers resume from their cursor). remind: always (lateness is handled by the
    reminder itself: "(late)" under 12 h, else folded into the digest). wake: always (a matter
    must wake). run: one period, at most 24 h ("24 h for weekly jobs"); one-time runs 24 h.
    """
    if kind in ("watch", "remind", "wake"):
        return None
    gap = sched.min_gap_s()
    return int(min(gap, 86400)) if gap is not None else 86400


def pick_offset_s(kind: str, sched: Schedule, rng: random.Random | None = None) -> int:
    """PA 2.4: a fixed random 0-4 min offset per recurring job, so hourly jobs do not all fire at
    :00. Reminders and one-time jobs keep their exact time (a reminder is a promise of a time)."""
    if kind == "remind" or sched.one_time:
        return 0
    return (rng or random.SystemRandom()).randint(0, MAX_OFFSET_S)


# ---- limits (decision 10) -----------------------------------------------------------------------


def _keys(obj, depth: int = 0) -> set[str]:
    """All keys in a JSON config, lowercased (nested dicts and lists included, bounded depth)."""
    out: set[str] = set()
    if depth > 5:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(str(k).lower())
            out |= _keys(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            out |= _keys(v, depth + 1)
    return out


def limit_violations(
    *, creator: str, kind: str, sched: Schedule, config: dict, active_in_scope: int
) -> list[str]:
    """Reasons a job may not be created as asked (empty list = allowed).

    The owner is never limited except by the absolute floor; an agent (Shelly) beyond decision 10's
    limits gets the reasons back and must ask him.
    """
    reasons: list[str] = []
    gap = sched.min_gap_s()
    if gap is not None and gap < ABSOLUTE_MIN_S:
        reasons.append(f"runs more often than every {ABSOLUTE_MIN_S} s")
    if kind == "watch" and config.get("source") not in WATCH_SOURCES:
        reasons.append(f"watch source must be one of {', '.join(WATCH_SOURCES)}")
    if creator == OWNER_CREATOR:
        return reasons
    if gap is not None:
        if kind == "watch":
            floor = MIN_INTERVAL_S.get(config.get("source"), DEFAULT_WATCH_MIN_S)
        elif kind == "run":
            # task 0054 (W20): a run that reads a web page is a web check (decision 10: 6 h)
            floor = MIN_INTERVAL_S["web"] if config.get("source") == "web" else AGENT_RUN_MIN_S
        else:
            floor = ABSOLUTE_MIN_S
        if gap < floor:
            reasons.append(f"{config.get('source') or kind} checks no more often than every {_human(floor)}")
    keys = _keys(config)
    if keys & LOGIN_KEYS or config.get("needs_login"):
        reasons.append("jobs with a login need Owner")
    if keys & CONTACT_KEYS:
        reasons.append("jobs that contact third parties need Owner")
    return reasons


# ---- runners (task 0102 F3: which kind + config source actually runs) ---------------------------
#
# The scheduler fires a kind only if a handler is registered (coordinator/main.py: watch and run
# through engine/web_path.py, remind built in; wake has none yet). Inside a handler the config
# source picks the runner: watch mail (email_path), watch web and run web (web_path), run style
# (profile_path), run data_map (awareness/data_map). Anything else raises "no runner" and fails
# every run (job 2: a `run` job with an empty config). Job repair's convert_kind and fix_config only
# accept a target listed here. A later package that adds a runner registers it (register_runner).
_RUNNER_SOURCES: dict[str, set[str]] = {"watch": {"mail", "web"}, "run": {"web", "style", "data_map"}}
_ANY_CONFIG = {"remind"}  # a reminder needs no config: its title (or brief) is the text


_HOOK_FIRED: set[tuple[str, str]] = set()  # (kind, source) fired by a package hook, never the scheduler


def register_runner(kind: str, source: str | None = None, *, hook_fired: bool = False) -> None:
    """A package that ships a runner for `kind` (and config source) lists it here. `hook_fired`:
    the package's own hook fires these jobs (their next_run_at stays NULL; the scheduler has no
    handler for them), so job repair must never give them a scheduler slot or create new ones."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if source is None:
        if hook_fired:
            raise ValueError("a hook-fired runner needs a config source")
        _ANY_CONFIG.add(kind)
    else:
        _RUNNER_SOURCES.setdefault(kind, set()).add(source)
        if hook_fired:
            _HOOK_FIRED.add((kind, source))


def hook_fired(kind: str, config: dict | None) -> bool:
    """True when a job of this kind and config source is fired by its package's hook, not the
    scheduler (S1 school: the 15:30 daily tick)."""
    src = (config or {}).get("source") if isinstance(config, dict) else None
    return isinstance(src, str) and (kind, src) in _HOOK_FIRED


def has_runner(kind: str, config: dict | None) -> bool:
    """True when a job of this kind with this config has code that runs it."""
    if kind in _ANY_CONFIG:
        return True
    src = (config or {}).get("source") if isinstance(config, dict) else None
    return isinstance(src, str) and src in _RUNNER_SOURCES.get(kind, set())


def runners() -> dict[str, list[str]]:
    """{kind: [sources]} of every kind that runs ([] = any config). Kinds missing have no runner."""
    out = {k: sorted(v) for k, v in _RUNNER_SOURCES.items() if v}
    out.update({k: [] for k in _ANY_CONFIG})
    return {k: out[k] for k in KINDS if k in out}


# ---- package runners (integration 0117 fix e) ------------------------------------------------------
# Registered here, at import of this module, so job repair sees them whatever was imported first.
# M1 0106: the text messages watch ({"source": "messages", "awareness": true}), routed by
# engine/email_path.py (messages_watch.is_messages_job) to messages_watch.lease / record.
register_runner("watch", "messages")
# S1 0112 (integration 0117 I2 fix a): one `watch` job per child ({"source": "school", "child"}),
# next_run_at NULL, fired by school.daily_tick (awareness hook, daily 15:30), never the scheduler.
register_runner("watch", "school", hook_fired=True)


def _human(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def dump_config(config: dict | None) -> str:
    cfg = config or {}
    if not isinstance(cfg, dict):
        raise ValueError("config must be a JSON object")
    text = json.dumps(cfg, sort_keys=True)
    if len(text) > 8000:
        raise ValueError("config too large")
    return text
