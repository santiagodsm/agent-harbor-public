"""Engine usage: counting model runs (no caps), `/usage` lines and the digest lines
(the design notes; the design notes).

Plain SQL, no process, no model (CLAUDE.md Rule 1).

- Every engine model run (a triage session, mail or web, an awareness step) gets one
  `engine_usage` row, recorded by the coordinator when the worker's report comes back (cost as
  Claude Code reported it). A triage answer served from the worker's 24 h cache is not a model run.
- Task 0143b (by design): the daily cap of decision 11
  (80 runs / USD 10 per owner and day) is gone. These runs go through Claude Code on his
  subscription, so their dollar figure is notional and never counts toward any budget. The only
  dollar guard in the system is the $100/month direct API budget (usage/budget.py, cost_kind
  'real'). `model_allowed` still fills the lease's `budget` field with today's counts, and
  `model_ok` is always true (kept so a worker on an older build reads it as "go").
- The `engine_budget_notice` table (migration) stays unused; nothing caps now.

The coordinator configures the time zone once (`configure`), because the lease is built inside the
repository's transaction where only a sqlite connection is at hand.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from agent_harbor.db.repository import iso
from agent_harbor.engine import jobs as J

# = migration 0037's engine_usage.kind CHECK. task 0070: profile_learn; task 0077: the awareness kinds;
# task 0099 (N0): the 2026-10-29 night's kinds
KINDS = (
    "triage_mail", "triage_web", "profile_learn", "learn", "consolidate", "brief", "tracker", "calendar",
    "data_map",
    "replan", "job_repair", "mail_auth", "triage_text", "school", "travel", "subscriptions", "action_tracker",
)


@dataclass
class Caps:
    """The engine's local-day settings. Only the time zone is left (task 0143b: no run/USD caps);
    the name stays because callers ask `caps().zone()`."""

    tz: str = ""  # "" = the machine's zone (matters_tz)

    def zone(self) -> str:
        return self.tz or J.local_tz_name()


_CAPS = Caps()


def configure(tz: str | None = None) -> Caps:
    """Called by the coordinator at start: the time zone of the local day."""
    global _CAPS
    _CAPS = Caps(tz or "")
    return _CAPS


def caps() -> Caps:
    return _CAPS


def local_day(now: datetime, tz: str | None = None) -> str:
    return now.astimezone(ZoneInfo(tz or _CAPS.zone())).date().isoformat()


def _q(c, sql: str, args=()) -> list:
    """Works with a sqlite3 connection (inside lease_next) and with the coordinator's Database."""
    if isinstance(c, sqlite3.Connection):
        return c.execute(sql, args).fetchall()
    return c.query(sql, args)


def owner_of(scope: str) -> str:
    """'personal:owner' -> 'owner'; a scope without a person ('personal') is the owner's."""
    return scope.split(":", 1)[1] if ":" in scope and scope.split(":", 1)[1] != "shared" else J.OWNER_CREATOR


def used(c, owner: str, day: str) -> tuple[int, float]:
    rows = _q(
        c,
        "SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd), 0) AS usd FROM engine_usage WHERE owner=? AND day=?",
        (owner, day),
    )
    return int(rows[0]["n"]), float(rows[0]["usd"])


def model_allowed(c, owner: str, now: datetime) -> dict:
    """The lease's `budget` field: {"model_ok": True, "runs", "usd"} (today's counts, informational).
    Task 0143b: never false; no daily cap exists."""
    n, usd = used(c, owner, local_day(now))
    return {"model_ok": True, "runs": n, "usd": round(usd, 4)}


def record(
    db,
    *,
    caller: str,
    scope: str,
    owner: str,
    kind: str,
    job_id,
    run_id,
    task_id,
    cost,
    model: str | None = None,
) -> bool:
    """One model run. True if recorded (a re-delivered completion is counted once). `model`
    (task 0077): the model that ran, 'sonnet' | 'opus'; anything else is stored as NULL."""
    from agent_harbor.awareness.models import reported

    if kind not in KINDS:
        raise ValueError(kind)
    cost_v = (
        float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None
    )
    with db.tx() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO engine_usage (caller, scope, owner, day, kind, job_id, run_id, task_id,"
            " cost_usd, created_at, model) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                caller,
                scope,
                owner,
                local_day(db.clock()),
                kind,
                job_id,
                run_id,
                task_id,
                cost_v,
                db.now(),
                reported(model),
            ),
        )
        return cur.rowcount == 1


def is_model_run(triage: dict | None) -> bool:
    """A report's triage block that really ran a session (not the cache, not 'nothing to triage')."""
    return isinstance(triage, dict) and triage.get("raw_kind") in ("structured_output", "result")


# ---- /usage and the digest -------------------------------------------------------------------------


def usage_lines(db, owner: str, days: int) -> list[str]:
    """Engine lines (today and the last `days` days). Counts only: these runs go through Claude Code
    on his subscription (not billed), so no dollar figure is shown as spend."""
    now = db.clock()
    today = local_day(now)
    n, _notional_usd = used(db, owner, today)  # subscription dollars: never shown as spend
    since = (now.astimezone(ZoneInfo(_CAPS.zone())).date() - timedelta(days=max(1, days) - 1)).isoformat()
    rows = db.query("SELECT COUNT(*) AS n FROM engine_usage WHERE owner=? AND day>=?", (owner, since))
    return [
        f"Engine today: {n} model run(s) (subscription, not billed)",
        f"Engine, last {days} day(s): {int(rows[0]['n'])} model run(s)",
    ]


def digest_section(
    db, scope: str, now: datetime, tz: str, since: datetime
) -> list[tuple[str, list[str], bool]]:
    """The digest's engine line (PA 1.4). Usage alone never makes a digest worth sending
    (counts = False). Task 0143b: a run count only (subscription runs, not billed; no cap)."""
    del tz, now  # kept in the signature for the digest registry
    rows = db.query(
        "SELECT COUNT(*) AS n FROM engine_usage WHERE owner=? AND created_at > ?",
        (owner_of(scope), iso(since.astimezone(UTC))),
    )
    n = int(rows[0]["n"])
    if not n:
        return []
    return [("Engine use since the last digest", [f"- {n} model run(s) (subscription, not billed)"], False)]


# ---- daily write counts (informational since task 0143b removed the executor's daily caps) ----


def writes_today(c, scope: str, now: datetime | None = None) -> dict[str, int]:
    """Reminders and events written today (local day) per role (the lease's `writes_today`).
    Counts what was done or may have been done (outcome_unknown). No cap reads it."""
    now = now or datetime.now(UTC)
    midnight = now.astimezone(ZoneInfo(caps().zone())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    rows = _q(
        c,
        "SELECT json_extract(payload, '$.target') AS role, COUNT(*) AS n FROM engine_action"
        " WHERE scope=? AND type IN ('reminder', 'calendar_event') AND decision IN ('silent', 'tell')"
        " AND state IN ('done', 'outcome_unknown') AND created_at >= ? GROUP BY role",
        (scope, iso(midnight)),
    )
    out = {"default": 0, "family": 0}
    for r in rows:
        out["family" if r["role"] == "family" else "default"] += int(r["n"])
    return out
