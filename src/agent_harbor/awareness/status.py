"""`agent-harbor awareness status` (handoff 2026-10-28 section 11; task 0077).

Read-only: counts per awareness table, last run per hook job, kill-switch states, today's engine
runs and USD by kind and model, outbound messages queued in the last hour. Never prints row
content (his personal data stays out of the orchestrator's notes).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import switches as SW

# migration -> tables (handoff section 7), with the owning package
TABLES: tuple[tuple[str, str], ...] = (
    ("memory_item", "A1"),
    ("memory_event", "A1"),
    ("instruction", "A3"),
    ("setting", "A4a"),
    ("setting_change", "A4a"),
    ("data_map", "A2b"),
    ("signal", "A7"),
    ("attention_weight", "A7"),
    ("calendar_class", "A8"),
    ("calendar_period", "A8"),
    ("tracker", "A9"),
    ("tracker_entry", "A9"),
    ("tracker_event", "A9"),
    # task 0099 (N0): the 2026-10-29 night (handoff section 7)
    ("run_failure", "F1"),
    ("job_repair", "F3"),
    ("mail_action", "X1"),
    ("sender_block", "X1"),
    ("unsubscribe_attempt", "X1"),
    ("text_chat", "M1"),
    ("text_handle", "M1"),
    ("browser_grant", "B1"),
    ("browser_session", "B1"),
    ("child_profile", "S1"),
    ("child_enrollment", "S1"),
    ("school_source", "S1"),
    ("school_issue", "S1"),
    ("school_brief", "S1"),
    ("school_calendar_event", "S1b"),
    ("trip", "S2"),
    ("trip_segment", "S2"),
    ("reservation", "S2"),
    ("fare_watch", "S2"),
    ("fare_price", "S2"),
    ("travel_cursor", "S2"),
    ("subscription_candidate", "S3"),
    ("subscription_evidence", "S3"),
    ("subscription_cursor", "S3"),
    ("action_item", "S4"),
    ("action_event", "S4"),
    ("weather_cache", "W1"),
    ("weather_call", "W1"),
)


def _count(db, table: str) -> str:
    try:
        return str(db.one(f"SELECT COUNT(*) FROM {table}")[0])  # noqa: S608 - fixed table names
    except sqlite3.Error:
        return "missing"


def status_lines(
    db, home: Path, switches: SW.Switches | None = None, now: datetime | None = None
) -> list[str]:
    from agent_harbor.db.repository import iso
    from agent_harbor.engine import budget as B

    now = now or db.clock()
    out = [f"schema {db.schema_version()}", "", "tables (rows):"]
    out += [f"  {t:<22} {_count(db, t):>8}  ({owner})" for t, owner in TABLES]
    state = HK.read_state(HK.state_path(home))
    out += ["", "hook jobs (last run):"]
    for h in HK.HOOKS:
        st = state.get(h.name) or {}
        last = st.get("at") or "never"
        out.append(f"  {h.name:<18} {last}{'' if st.get('ok', True) else '  (FAILED)'}")
    sw = (switches or SW.default()).states()
    out += ["", "switches: " + ", ".join(f"{k}={'on' if v else 'OFF'}" for k, v in sw.items())]
    day = B.local_day(now)
    try:
        rows = db.query(
            "SELECT kind, COALESCE(model, '?') AS model, COUNT(*) AS n, COALESCE(SUM(cost_usd), 0) AS usd"
            " FROM engine_usage WHERE day=? GROUP BY kind, model ORDER BY kind, model",
            (day,),
        )
    except sqlite3.Error:
        rows = []
    out += ["", f"engine runs today ({day}):"]
    out += [f"  {r['kind']:<14} {r['model']:<7} {r['n']:>4} runs  ${float(r['usd']):.2f}" for r in rows] or [
        "  none"
    ]
    since = iso(now - timedelta(hours=1))
    q = db.one("SELECT COUNT(*) FROM outbound_message WHERE created_at >= ?", (since,))
    out += ["", f"outbound queued in the last hour: {q[0] if q else 0}"]
    return out
