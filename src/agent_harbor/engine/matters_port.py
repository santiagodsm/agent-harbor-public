"""The matters port: how the engine operations (engine/act.py, W14) reach matters (W13).

W13 (task 0047, migration 0018) owns the `matter`, `matter_event` and `matter_link` tables and
`engine/matters.py`. It was built in parallel with W14, so W14 talks to matters only through this
narrow interface. The integrator wires W13's real API to it with a small adapter
(the design notes lists the expected signatures); until then the coordinator holds
`UnavailableMatters`, which refuses every call, so matter operations fail closed with a clear
reason ("matters are not available yet") and nothing else breaks.

Matters are caller-neutral like the rest of the engine (PA 2.7): every row carries caller, scope and
owner, decided by the coordinator, never by model text. States (PA 1.2): open,
waiting_on_owner, waiting_on_other, scheduled -> done | dropped. Every state except done/dropped
has a next action date (W13 enforces it; the fake below too, so tests catch a missing date).

A matter is returned as a plain dict with at least these keys:
    matter_id, caller, scope, owner, title, kind, state, next_action, next_action_at, due_at,
    priority, summary
Times are ISO 8601 UTC strings (agent_harbor.db.repository.iso) or None.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

STATES = ("open", "waiting_on_owner", "waiting_on_other", "scheduled", "done", "dropped")
OPEN_STATES = STATES[:4]
CLOSED_STATES = ("done", "dropped")
PRIORITIES = ("low", "normal", "high", "urgent")
LINK_KINDS = ("email", "file", "event", "reminder", "url", "job", "telegram", "matter")
# fields matter_update may change (state included: closing and undo go through update)
UPDATABLE = ("title", "kind", "state", "next_action", "next_action_at", "due_at", "priority", "summary")


class MattersUnavailable(RuntimeError):
    """The matters store is not wired (W13 not integrated yet)."""


class MatterNotFound(LookupError):
    pass


@runtime_checkable
class MattersPort(Protocol):
    def open(
        self,
        *,
        caller: str,
        scope: str,
        owner: str,
        actor: str,
        origin: str,
        title: str,
        kind: str = "",
        summary: str = "",
        next_action: str = "",
        next_action_at: str | None = None,
        due_at: str | None = None,
        priority: str = "normal",
        state: str = "open",
    ) -> int:
        """Create a matter; returns its id. Raises ValueError on bad fields."""
        ...

    def update(self, matter_id: int, *, actor: str, origin: str, **fields) -> dict:
        """Change some of UPDATABLE; returns the PREVIOUS values of the fields it changed (the undo).
        Raises MatterNotFound, ValueError."""
        ...

    def add_event(self, matter_id: int, *, actor: str, origin: str, kind: str, text: str) -> int:
        """Append one history event; returns its id."""
        ...

    def link(self, matter_id: int, *, actor: str, origin: str, kind: str, ref: str, label: str = "") -> int:
        """Attach an email, file, event, URL, job, Telegram message... ; returns the link id."""
        ...

    def list(
        self, *, scope: str, states: tuple[str, ...] | None = None, query: str | None = None, limit: int = 50
    ) -> list[dict]:
        """Matters of one scope (newest next date first is fine); `query` filters on title/kind."""
        ...

    def get(self, matter_id: int) -> dict | None: ...


class UnavailableMatters:
    """Default until the integrator wires W13: every call fails closed."""

    REASON = "matters are not available yet (the matters store is not installed)"

    def _no(self, *a, **k):
        raise MattersUnavailable(self.REASON)

    open = update = add_event = link = list = get = _no
