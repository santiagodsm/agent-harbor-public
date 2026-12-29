"""/usage in Telegram (task 0141, two-line split by task 0143b): month-to-date API spend against
the budget, today's spend, the split by model, and the subscription runs. DB only (ledger
`llm_call`), plain code. The page has the details: USAGE_URL.

Two separate things, never mixed (the owner, 2026-11-16):
- "API (billed)": REAL rows only (cost_kind='real': the shared API key's spend). The $100/month
  guard (usage/budget.py, budget.api_monthly_usd) counts exactly these rows.
- "Subscription runs (not billed)": every NOTIONAL row (cost_kind='notional': `claude -p` / Claude
  Code on his subscription, every path: chat_cli, handoff, batch, dev, review, other). A count
  only: their notional dollar figure is never shown as spend and never counts toward any budget.
"""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

from agent_harbor.db.repository import iso
from agent_harbor.personal import SETTINGS
from agent_harbor.usage import budget as B

USAGE_URL = f"https://{SETTINGS.tailnet_host}:8443/usage"
MODEL_NAMES = {
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-sonnet-5": "Sonnet 5",
    "claude-opus-5-5": "Opus 5.5",
    "claude-opus-4-8": "Opus 4.8",
    "sonnet": "Sonnet",
    "opus": "Opus",
}


def _name(model) -> str:
    return MODEL_NAMES.get(str(model or ""), str(model or "unknown"))


def stats(db, now: datetime | None = None) -> dict:
    now = now or db.clock()
    st = B.status(db, now)
    tz = B.his_tz(db)
    z = ZoneInfo(tz)
    day_start = datetime.combine(now.astimezone(z).date(), time(0)).replace(tzinfo=z)
    start = st.month_start_utc
    today = db.one(
        "SELECT COALESCE(SUM(cost_usd), 0) AS s FROM llm_call WHERE cost_kind='real' AND ts >= ?",
        (iso(day_start),),
    )
    by_model = [
        {"model": _name(r["model"]), "usd": float(r["s"] or 0), "calls": int(r["n"])}
        for r in db.query(
            "SELECT model, SUM(cost_usd) AS s, COUNT(*) AS n FROM llm_call WHERE cost_kind='real' AND ts >= ?"
            " GROUP BY model ORDER BY s DESC",
            (start,),
        )
    ]
    fast = db.one(
        "SELECT COUNT(DISTINCT COALESCE(task_id, -id)) AS n FROM llm_call WHERE path='fast' AND ts >= ?",
        (start,),
    )
    sub = db.one(
        "SELECT COUNT(DISTINCT COALESCE(task_id, -id)) AS n FROM llm_call"
        " WHERE path IN ('chat_cli', 'handoff') AND ts >= ?",
        (start,),
    )
    # every subscription (notional) run this month, all paths: one ledger row per execution
    runs = db.one("SELECT COUNT(*) AS n FROM llm_call WHERE cost_kind='notional' AND ts >= ?", (start,))
    return {
        "month": st.month,
        "spent": float(st.spent_usd),
        "budget": float(st.budget_usd),
        "level": st.level,
        "today": float(today["s"] or 0) if today else 0.0,
        "by_model": by_model,
        "fast_turns": int(fast["n"] or 0) if fast else 0,
        "sub_turns": int(sub["n"] or 0) if sub else 0,
        "sub_runs": int(runs["n"] or 0) if runs else 0,
    }


def text(db, now: datetime | None = None) -> str:
    s = stats(db, now)
    pct = (100.0 * s["spent"] / s["budget"]) if s["budget"] > 0 else 100.0
    lines = [
        f"API (billed): ${s['spent']:.2f} of ${s['budget']:.0f} this month ({pct:.0f}%, {s['month']})",
        f"Subscription runs (not billed): {s['sub_runs']} runs this month",
        f"API today: ${s['today']:.2f}",
    ]
    if s["by_model"]:
        lines.append(
            "By model: "
            + ", ".join(f"{m['model']} ${m['usd']:.2f} ({m['calls']} calls)" for m in s["by_model"])
        )
    turns = s["fast_turns"] + s["sub_turns"]
    lines.append(
        f"Chat turns this month: {turns} ({s['fast_turns']} fast path, {s['sub_turns']} subscription path)"
    )
    if s["level"] == "over":
        lines.append("Budget reached: fast replies are paused; chat uses the subscription path.")
    elif s["level"] == "warn":
        lines.append("Over 80% of the budget; fast replies still on.")
    lines.append(f"Details: {USAGE_URL}")
    return "\n".join(lines)
