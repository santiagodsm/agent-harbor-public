"""Worker-side usage client (task 0136, WP7) for the chat lane's fast path (WP6).

client = UsageClient(daemon._post)          # any post(path, json) -> httpx.Response
ledger.record_call(client.post_row, path="fast", model=..., cost_kind="real", usage=response.usage, ...)
guard = budget.BudgetGuard(client.budget)   # 60 s cache, fails closed
if not guard.allows_fast_path(): ...        # -> CLI path
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from agent_harbor.usage import ledger

_POSTED = (*ledger.ROW_FIELDS,)


class UsageClient:
    def __init__(self, post: Callable[[str, dict], Any]):
        self._post = post

    def post_row(self, row: dict) -> int | None:
        """A `ledger.record_call` sink: sends the built row; returns the ledger id. Raises on HTTP
        errors (record_call catches and logs; the turn goes on)."""
        body = {k: row.get(k) for k in _POSTED if k != "agent" and row.get(k) is not None}
        r = self._post("/v1/usage/calls", body)
        r.raise_for_status()
        return r.json().get("id")

    def budget(self) -> dict:
        """The guard's status dict (BudgetGuard accepts it). Raises on any error (guard fails closed)."""
        r = self._post("/v1/usage/budget", {})
        r.raise_for_status()
        return r.json()["budget"]
