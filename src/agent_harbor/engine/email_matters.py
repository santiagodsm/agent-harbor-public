"""The email path's narrow port to matters (W13 builds them in parallel: migration 0018,
`agent_harbor.engine.matters`). the design notes, 2.3, 7.3.

The email path needs four things from matters and nothing else:

    open_for_item(spec)                -> matter_id   create the matter for one email, once
    find_by_email(scope, message_id)   -> matter_id | None
    link(matter_id, kind, ref, label, origin)        tie an email, reminder, event ... to it
    note(matter_id, text, origin)                     append one history line

`open_for_item` is keyed by the item (PA 2.3: "matter creation from an item is keyed by the
item"): a retried triage, or a second proposal for the same email, finds the matter through its
`email` link instead of opening a second one.

The real implementation is `agent_harbor.engine.matters_adapter.MattersAdapter` (wave A
integration, task 0050): one adapter over W13's `engine/matters.py` for this port and W14's
`engine/matters_port.py`. Cards appear in the Matters topic like any other matter.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger("agent_harbor.engine.email_matters")

LINK_KINDS = ("email", "thread", "file", "event", "reminder", "url", "job", "task", "note")


@dataclass(frozen=True)
class MatterSpec:
    caller: str
    scope: str
    owner: str
    origin: str  # item:mail:<Message-ID>
    message_id: str
    title: str
    kind: str
    next_action: str
    next_action_at: str  # ISO 8601 (UTC); every open matter has one (PA 1.2)
    due_at: str | None
    priority: str  # low | normal | high | urgent
    summary: str
    creator: str = "shelly"


class MatterPort(Protocol):
    def available(self) -> bool: ...

    def find_by_email(self, scope: str, message_id: str) -> int | None: ...

    def open_for_item(self, spec: MatterSpec) -> int: ...

    def link(self, matter_id: int, kind: str, ref: str, label: str, origin: str) -> None: ...

    def note(self, matter_id: int, text: str, origin: str) -> None: ...


class FakeMatters:
    """In-memory port for tests (and a reference of the semantics the adapter must keep)."""

    def __init__(self, available: bool = True):
        self._available = available
        self.matters: dict[int, MatterSpec] = {}
        self.links: list[tuple[int, str, str, str]] = []
        self.notes: list[tuple[int, str, str]] = []

    def available(self) -> bool:
        return self._available

    def find_by_email(self, scope: str, message_id: str) -> int | None:
        for mid, kind, ref, _ in self.links:
            if kind == "email" and ref == message_id and self.matters[mid].scope == scope:
                return mid
        return None

    def open_for_item(self, spec: MatterSpec) -> int:
        found = self.find_by_email(spec.scope, spec.message_id)
        if found is not None:
            return found
        mid = len(self.matters) + 1
        self.matters[mid] = spec
        self.links.append((mid, "email", spec.message_id, ""))
        return mid

    def link(self, matter_id: int, kind: str, ref: str, label: str, origin: str) -> None:
        if kind not in LINK_KINDS:
            raise ValueError(kind)
        if (matter_id, kind, ref) not in {(m, k, r) for m, k, r, _ in self.links}:
            self.links.append((matter_id, kind, ref, label))

    def note(self, matter_id: int, text: str, origin: str) -> None:
        self.notes.append((matter_id, text, origin))
