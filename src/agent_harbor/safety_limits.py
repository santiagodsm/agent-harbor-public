"""Task 0144: the digest line for the three SAFETY LIMITS (the owner approved 2026-11-17).

Task 0143b removed every cap on agent work. Task 0144 restored exactly three limits, with their
previous values, because they guard actions that untrusted input triggers on its own, not work
The owner asks for (anything he asks for in chat stays unlimited):

1. engine/executor.FAMILY_WRITES_PER_DAY_SAFETY_LIMIT = 5: family calendar / shared-list writes a
   day from email, web or texts triage.
2. incidents.AGENT_CLOSES_PER_HOUR_SAFETY_LIMIT = 5: incidents agents close on their own in an
   hour (critical ones still need his OK, as before).
3. engine/executor.PROPOSALS_PER_RUN_SAFETY_LIMIT = 60: proposals acted on per triage run.

Nothing over a limit is dropped silently and he is never asked to fix anything: the item waits
(an incident stays open, a write or proposal is recorded `defer`) and this section adds one plain
line per limit to the digest. Read-only.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from agent_harbor.db.repository import iso

log = logging.getLogger("agent_harbor.safety_limits")

MAX_TITLES = 5  # titles named in the family line; the rest is a count ("and N more")


def _titles(rows) -> list[str]:
    out = []
    for r in rows:
        try:
            t = str((json.loads(r["payload"] or "{}") or {}).get("title") or "").strip()
        except (TypeError, ValueError):
            t = ""
        if t:
            out.append(t[:60])
    return out


def lines(db, scope: str, since: datetime) -> list[str]:
    """One plain line per safety limit that held something since `since` (none: [])."""
    from agent_harbor.engine import executor as X
    from agent_harbor.engine.act import DEFAULT_SCOPE
    from agent_harbor.incidents import AGENT_CLOSES_PER_HOUR_SAFETY_LIMIT

    after = iso(since.astimezone(UTC))
    out: list[str] = []
    fam = db.query(
        "SELECT payload FROM engine_action WHERE scope=? AND decision='defer' AND reason LIKE ?"
        " AND created_at > ? ORDER BY action_id",
        (scope, X.SAFETY_REASON_FAMILY + "%", after),
    )
    if fam:
        names = _titles(fam)
        shown = "; ".join(names[:MAX_TITLES])
        more = len(fam) - min(len(names), MAX_TITLES)
        tail = (f": {shown}" if shown else "") + (f" and {more} more" if shown and more > 0 else "")
        out.append(
            f"- Safety limit: {len(fam)} family calendar/list item(s) from email, texts or web pages were not"
            f" written (limit {X.FAMILY_WRITES_PER_DAY_SAFETY_LIMIT} a day){tail}"
        )
    props = db.query(
        "SELECT COUNT(*) AS n FROM engine_action WHERE scope=? AND decision='defer' AND reason LIKE ?"
        " AND created_at > ?",
        (scope, X.SAFETY_REASON_PROPOSALS + "%", after),
    )
    n = int(props[0]["n"]) if props else 0
    if n:
        out.append(
            f"- Safety limit: {n} suggestion(s) past {X.PROPOSALS_PER_RUN_SAFETY_LIMIT} in one triage"
            " run were recorded, not acted on"
        )
    if scope == DEFAULT_SCOPE:  # incidents are the machine's: his own digest only
        held = db.query(
            "SELECT DISTINCT entity FROM audit_event WHERE operation='incident.close_held' AND ts > ?"
            " ORDER BY entity",
            (after,),
        )
        if held:
            ids, still = [], []
            for r in held:
                try:
                    iid = int(str(r["entity"] or "").split(":", 1)[1])
                except (IndexError, ValueError):
                    continue
                ids.append(f"#{iid}")
                row = db.one("SELECT status FROM incident WHERE incident_id=?", (iid,))
                if row is not None and row["status"] in ("open", "muted"):
                    still.append(f"#{iid}")
            state = f"; still open: {', '.join(still)}" if still else "; all closed since"
            out.append(
                f"- Safety limit: agents waited to close {', '.join(ids)} (limit"
                f" {AGENT_CLOSES_PER_HOUR_SAFETY_LIMIT} closes an hour on their own){state}"
            )
    return out


def digest_section(
    db, scope: str, now: datetime, tz: str, since: datetime
) -> list[tuple[str, list[str], bool]]:
    """engine.matters.DIGEST_EXTRAS entry: ("Safety limits", lines, counts=True) or nothing."""
    del now, tz
    got = lines(db, scope, since)
    return [("Safety limits", got, True)] if got else []
