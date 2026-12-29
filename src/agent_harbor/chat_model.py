"""/model: which model answers chat turns (task 0141, the owner 2026-11-16).

Setting `chat.model` (settings_registry): `auto` (default: Sonnet 5.5, Opus 5.5 for hard turns, the
router's rule), `sonnet` or `opus`. Never Haiku: anything else is refused here and by the
registry's enum, and the worker's model allowlist checks again before a model starts.

- Coordinator: `current(db)`, `set_model(db, choice, actor)` (his tap in his private chat is the
  approval: the button is his own command's answer), `lease_value(c)` for the lease
  (`chat_model`, added to every chat lease by coordinator/fast_api.lease_fields).
- Worker: `fast_role(pref, router_role)` and `cli_model(pref, default)`. Opus turns on the fast path
  are still real API money and count against the budget guard (the guard runs before every turn).
"""

from __future__ import annotations

import json
import logging

log = logging.getLogger("agent_harbor.chat_model")

KEY = "chat.model"
CHOICES = ("auto", "sonnet", "opus")
PERSON = "owner"
SCOPE = "personal:owner"
CB = "mdl:"  # mdl:<choice>
LABELS = {
    "auto": "Auto (Sonnet 5.5, Opus 5.5 for hard questions)",
    "sonnet": "Sonnet 5.5 for every chat",
    "opus": "Opus 5.5 for every chat",
}


def normalize(value) -> str:
    v = str(value or "").strip().strip('"').lower()
    return v if v in CHOICES else "auto"


def current(c, person: str = PERSON, scope: str = SCOPE) -> str:
    from agent_harbor.awareness import settings as S

    try:
        return normalize(S.explicit(c, person, scope, KEY))
    except Exception:  # noqa: BLE001
        return "auto"


lease_value = current


def set_model(db, choice: str, actor: str, person: str = PERSON, scope: str = SCOPE) -> str:
    """Store his choice. Returns the confirmation line. Refuses anything but the three choices."""
    from agent_harbor.awareness import settings as S

    choice = str(choice or "").strip().lower()
    if choice not in CHOICES:
        return "Only auto, sonnet or opus (never Haiku)."
    import hashlib

    now = db.now()
    raw = json.dumps(choice)
    with db.tx() as c:
        row = c.execute(
            "SELECT value, version FROM setting WHERE person=? AND scope=? AND key=?", (person, scope, KEY)
        ).fetchone()
        version = (int(row["version"]) + 1) if row is not None else 1
        # his own /model tap is the approval: one applied setting_change row records it
        cur = c.execute(
            "INSERT INTO setting_change (person, scope, key, old_value, new_value, payload_sha256, status,"
            " requested_by, origin, decided_by, decided_at, created_at)"
            " VALUES (?,?,?,?,?,?,'applied',?,'command',?,?,?)",
            (
                person,
                scope,
                KEY,
                row["value"] if row is not None else None,
                raw,
                hashlib.sha256(f"{KEY}={raw}".encode()).hexdigest(),
                actor,
                actor,
                now,
                now,
            ),
        )
        c.execute(
            "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
            " VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT (person, scope, key) DO UPDATE SET value=excluded.value, version=excluded.version,"
            " change_id=excluded.change_id, updated_at=excluded.updated_at",
            (person, scope, KEY, raw, version, int(cur.lastrowid), now),
        )
    try:
        S.invalidate()
    except Exception:  # noqa: BLE001
        pass
    db.audit(actor, "setting.chat_model", "ok", entity=f"setting:{KEY}", metadata={"value": choice})
    return f"Chat model: {LABELS[choice]}."


def text(c) -> str:
    cur = current(c)
    return (
        f"Chat model now: {LABELS[cur]}.\nIt applies to every chat turn (fast replies and the full "
        "path). Opus fast replies count against the $100 API budget."
    )


def markup(c) -> dict:
    cur = current(c)
    row = [
        {"text": ("✓ " if k == cur else "") + k.capitalize(), "callback_data": f"{CB}{k}"} for k in CHOICES
    ]
    return {"inline_keyboard": [row]}


# ---- worker side -------------------------------------------------------------------------------------


def fast_role(pref, router_role: str) -> str:
    """The fast-path role for this turn: the router's (auto) or his fixed choice."""
    p = normalize(pref)
    if p == "sonnet":
        return "chat_fast"
    if p == "opus":
        return "chat_hard"
    return router_role


def may_escalate(pref) -> bool:
    """Sonnet's one escalation to Opus (round-trip cap) only in auto."""
    return normalize(pref) == "auto"


def cli_model(pref, default: str) -> str:
    p = normalize(pref)
    return p if p in ("sonnet", "opus") else default
