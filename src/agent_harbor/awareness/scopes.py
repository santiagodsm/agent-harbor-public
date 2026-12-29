"""Which scopes get summaries and the producers that follow them (moved out of summaries.py at
integration 0117 I2 so coordinator-side callers such as subscriptions and weather do not import
the summary module's worker step; summaries.scopes is this function)."""

from __future__ import annotations

from agent_harbor.awareness import attention as A


def scopes(co) -> list[tuple[str, str, str, str]]:
    """(caller, scope, owner, person) for every scope that gets summaries. Today: the personal
    matters scope (family scopes join with the family phase)."""
    from agent_harbor.engine import matters as M

    w = M.PERSONAL
    return [(w.caller, w.scope, w.owner, A.person_for(co.db, w.scope))]
