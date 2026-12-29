"""One adapter over W13's matters store for both narrow ports (wave A integration, task 0050).

- W14 `engine/matters_port.MattersPort` (engine/act.py: the engine tool, commands, words): open /
  update / add_event / link / list / get, times as ISO UTC strings, `update` returns the PREVIOUS
  values of the fields it changed (W14 keeps its own [Undo] from them). the design notes.
- W15 `engine/email_matters.MatterPort` (engine/email_path.py: the email path): available /
  find_by_email / open_for_item / link / note. the design notes.

Both write through `agent_harbor.engine.matters.Matters` (W13, the design notes) on the
coordinator's `Database`. W13's writes join an outer `db.tx()`, so a matter change made inside
EngineDesk's transaction commits (or rolls back) together with its `engine_action` row.

Translation rules (the two ports were written before W13 existed):
- Times: W13 stores ISO UTC (`repository.iso`). Any ISO 8601 text is accepted here; text without
  an offset is LOCAL time in `tz` (W15 sends `2026-11-03T09:00:00` meaning 09:00 at home).
- Link kinds: W13's table has a CHECK on kind. W14's `telegram` and `matter` kinds have no W13
  column value, so they are stored as kind `note` with the ref prefixed (`telegram:<chat>:<msg>`,
  `matter:<id>`); nothing is lost and the ref stays unique per matter.
- Actor: W13 treats `telegram:*` actors as the owner (no extra notifying line: he already got the
  confirmation with [Undo]). W14 calls him `owner`, so the adapter maps that actor to
  notify=False the same way; Shelly's and the engine's changes follow W13's rules (PA 7.1).
- Errors: W13's NotFound becomes the port's MatterNotFound; ValueError passes through.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from agent_harbor.db.repository import iso, parse_iso
from agent_harbor.engine import jobs as J
from agent_harbor.engine import matters as M
from agent_harbor.engine.email_matters import MatterSpec
from agent_harbor.engine.matters_port import MatterNotFound

log = logging.getLogger("agent_harbor.engine.matters_adapter")

OWNER_ACTORS = ("owner",)  # W14's actor for the owner's commands, words and undo
_FOREIGN_KINDS = ("telegram", "matter")  # W14 link kinds with no W13 column value


def _row(r) -> dict | None:
    return dict(r) if r is not None else None


class MattersAdapter:
    """W13's Matters behind W14's MattersPort and W15's MatterPort."""

    def __init__(self, db, tz=None):
        """`tz`: an IANA zone name, or a callable returning one (the coordinator passes its
        `matters_tz` setting, read at each call); empty/None = the machine's zone."""
        self.db = db
        self.store = M.Matters(db)
        self._tz = tz

    # ---- helpers ---------------------------------------------------------------------------------

    def tz(self) -> str:
        z = self._tz() if callable(self._tz) else self._tz
        return z or J.local_tz_name()

    def _when(self, value) -> datetime | None:
        """ISO text (offset or local) or an aware datetime -> aware UTC datetime; None stays None."""
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.tz()))
        return dt.astimezone(UTC)

    def _fields(self, fields: dict) -> dict:
        out = {}
        for k, v in fields.items():
            if k not in M.FIELDS:
                continue  # bookkeeping columns (closed_at, woke_at ...) are W13's own business
            out[k] = self._when(v) if k in ("next_action_at", "due_at") else v
        return out

    @staticmethod
    def _notify(actor: str) -> bool | None:
        return False if actor in OWNER_ACTORS else None

    # ---- W14: MattersPort --------------------------------------------------------------------------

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
        creator: str | None = None,
    ) -> int:
        nat = self._when(next_action_at)
        if nat is None:
            raise ValueError("a new matter needs a next action date (PA 1.2)")
        if creator is None:
            creator = owner if actor in OWNER_ACTORS else caller
        ch = self.store.open(
            M.Who(caller, scope, owner),
            title=title,
            next_action_at=nat,
            actor=actor,
            origin=str(origin)[:120],
            next_action=next_action,
            state=state,
            kind=kind,
            due_at=self._when(due_at),
            priority=priority,
            summary=summary,
            creator=creator,
        )
        return int(ch.matter_id)

    def update(self, matter_id: int, *, actor: str, origin: str, **fields) -> dict:
        """Returns the PREVIOUS values of the fields that really changed ({} = nothing changed)."""
        with self.db.tx():
            row = self.store.get(matter_id)
            if row is None:
                raise MatterNotFound(f"no matter {matter_id}")
            before = dict(row)
            vals = self._fields(fields)
            reopening = vals.get("state") in M.ACTIVE and before["state"] in M.CLOSED
            if reopening and "next_action_at" not in vals:
                # an [Undo] of a close (or a reopen by words) after the old date passed: W13 wants a
                # new date; give the next 24 h like W13's own reopen
                old = before.get("next_action_at")
                if not old or parse_iso(old) <= self.db.clock():
                    vals["next_action_at"] = self.db.clock() + timedelta(days=1)
            try:
                ch = self.store.update(
                    matter_id,
                    actor=actor,
                    origin=str(origin)[:120],
                    notify=self._notify(actor),
                    **vals,
                )
            except M.NotFound as e:
                raise MatterNotFound(str(e)) from None
            if ch is None:
                return {}
            after = self.store.get(matter_id)
        return {k: before[k] for k in M.FIELDS if before.get(k) != after[k]}

    def add_event(self, matter_id: int, *, actor: str, origin: str, kind: str, text: str) -> int:
        try:
            return int(
                self.store.add_event(matter_id, actor=actor, origin=str(origin)[:120], text=text, type_=kind)
            )
        except M.NotFound as e:
            raise MatterNotFound(str(e)) from None

    def link(
        self,
        matter_id: int,
        kind: str,
        ref: str,
        label: str = "",
        origin: str = "engine",
        *,
        actor: str = "engine",
    ) -> int:
        """W14 calls it with keywords (actor, origin, kind, ref, label); W15 positionally
        (matter_id, kind, ref, label, origin) with the engine as actor. Returns the link id."""
        if kind in _FOREIGN_KINDS:
            kind, ref, label = "note", f"{kind}:{ref}", (label or kind)
        try:
            self.store.link(matter_id, kind, ref, actor=actor, origin=str(origin)[:120], label=label)
        except M.NotFound as e:
            raise MatterNotFound(str(e)) from None
        row = self.db.one(
            "SELECT link_id FROM matter_link WHERE matter_id=? AND kind=? AND ref=?",
            (int(matter_id), kind, ref),
        )
        return int(row["link_id"])

    def list(
        self, *, scope: str, states: tuple[str, ...] | None = None, query: str | None = None, limit: int = 50
    ) -> list[dict]:
        rows = [dict(r) for r in self.store.list(scope, states=tuple(states or M.STATES), limit=500)]
        if query:
            words = [w for w in query.lower().split() if w]
            rows = [r for r in rows if all(w in f"{r['title']} {r['kind']}".lower() for w in words)]
        return rows[: int(limit)]

    def get(self, matter_id: int) -> dict | None:
        return _row(self.store.get(matter_id))

    # ---- W15: MatterPort (email path) ----------------------------------------------------------------

    def available(self) -> bool:
        return True

    def find_by_email(self, scope: str, message_id: str) -> int | None:
        rows = self.store.find_by_link(scope, "email", message_id)
        return int(rows[0]["matter_id"]) if rows else None

    def open_for_item(self, spec: MatterSpec) -> int:
        """Keyed by the email (PA 2.3): a retried triage finds the matter through its email link."""
        with self.db.tx():
            found = self.find_by_email(spec.scope, spec.message_id)
            if found is not None:
                return found
            mid = self.open(
                caller=spec.caller,
                scope=spec.scope,
                owner=spec.owner,
                actor="engine",
                origin=spec.origin,
                title=(spec.title or "(no subject)")[:200],
                kind=spec.kind[:40],
                summary=spec.summary[:2000],
                next_action=spec.next_action[:500],
                next_action_at=spec.next_action_at or iso(self.db.clock()),
                due_at=spec.due_at,
                priority=spec.priority if spec.priority in M.PRIORITIES else "normal",
                creator=spec.creator,
            )
            self.store.link(mid, "email", spec.message_id, actor="engine", origin=str(spec.origin)[:120])
        return mid

    def note(self, matter_id: int, text: str, origin: str) -> None:
        self.store.add_event(matter_id, actor="engine", origin=str(origin)[:120], text=text)
