"""Access and autonomy settings in force for one execution (the design notes; task 0085 A4b).

The coordinator puts an effective-settings snapshot in every lease (`lease["settings"]`):

    {"person": "owner", "scope": "personal:owner",
     "values": {"access.drive.personal": "full", "access.drive.work": "read", ...},
     "sha256": "<hash of person, scope and values>"}

`values` holds the fixed `access.*` keys (effective: his row, else the registry default) plus his
explicit `autonomy.*` and `tools.*` rows. The worker recomputes the hash (`verify`): a lease
without a snapshot (older coordinator, a task with no person) means today's behaviour; a snapshot
that is malformed or whose hash does not match is not trusted and the session runs RESTRICTED
(Drive read only, no calendar/reminders/contacts writes): fail closed, logged.
The hash is an integrity check (a lease damaged or cut short in transit, a coordinator/worker
mismatch), not forgery protection: it has no key, so anyone who can rewrite the lease can
recompute it. Risky types are protected separately (they stay `ask` whatever the snapshot says,
and the approval itself is bound to the coordinator's record).

Who enforces what (the risky-actions hook is log-only, night 1 Q2, so nothing here relies on it):
- `worker/session.py`: drops catalog and personal tools that are off (`tools.<name>.enabled`
  false; Drive when both accounts are `off`; contacts-write when contacts writes are off) and sets
  the env flags below, which the tool wrappers honour (write subcommands refuse with exit 4).
- `engine/executor.decide`: `autonomy.<type>` and `access.calendar.write` / `.reminders.write`
  from the same snapshot (`current()` while the worker runs an engine step). The setup file
  `engine-connectors.json` stays a hard off switch: off there beats on here. Risky types
  (RISKY_TYPES) stay `ask` whatever the snapshot says.
Honest limit (design 7.4): workers run as the same user without a sandbox, so a session that
unsets an env flag or calls the helper binary directly is not stopped by this; it is a guard
against mistakes and injected text, like everything else.

Standard library only (the worker and the tool wrappers import it).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field

from agent_harbor.awareness import settings_registry as REG
from agent_harbor.personal import SETTINGS

log = logging.getLogger("agent_harbor.awareness.access")

LEASE_KEY = "settings"
PREFIXES = ("access.", "autonomy.", "tools.")
# Fixed keys always in the snapshot (effective value); pattern keys only when he set them.
FIXED_KEYS = (
    "access.drive.personal",
    "access.drive.work",
    "access.calendar.write",
    "access.reminders.write",
    "access.contacts.write",
)
# Env flags for the wrappers. Unset = full access (today). Any other value than "full" = limited.
ENV_DRIVE = {"personal": "HARBOR_ACCESS_DRIVE_PERSONAL", "work": "HARBOR_ACCESS_DRIVE_WORK"}
ENV_WRITE = {
    "calendar": "HARBOR_ACCESS_CALENDAR",
    "reminders": "HARBOR_ACCESS_REMINDERS",
    "contacts": "HARBOR_ACCESS_CONTACTS",
}
# Catalog tool per write switch: a `read` flag on the wrapper (cal, reminders) or the whole tool
# dropped (contacts-write only writes; reading contacts is the separate `contacts` tool).
WRITE_TOOL = {"calendar": "cal", "reminders": "reminders"}
DROP_WHEN_NO_WRITE = {"contacts": "contacts-write"}
DRIVE_TOOL = "drive"
# Whose accounts (review round 2, finding 2): the one map for the tools (engine/tool_cli), the
# coordinator (tracker sources) and the worker readers. The Drive accounts and the Mail allowlist
# (written in the setup session: personal accounts only, never the work account) belong to
# ACCOUNTS_PERSON. Work accounts are never read by trackers. Family phase: one map per person.
DRIVE_ACCOUNTS = {"personal": SETTINGS.mail_personal}
if SETTINGS.mail_work:
    DRIVE_ACCOUNTS["work"] = SETTINGS.mail_work
WORK_ACCOUNTS = frozenset({"work"})
ACCOUNTS_PERSON = "owner"


def owns_accounts(person: str | None, scope: str | None) -> bool:
    """True only for the accounts' owner in his own scope (`personal:<person>`)."""
    return bool(person) and person == ACCOUNTS_PERSON and scope == f"personal:{person}"


def personal_accounts(person: str | None, scope: str | None) -> dict[str, str]:
    """{key: address} of the non-work Drive accounts `person` owns, read in `scope`; empty unless
    owns_accounts(person, scope)."""
    if not owns_accounts(person, scope):
        return {}
    return {k: v for k, v in DRIVE_ACCOUNTS.items() if k not in WORK_ACCOUNTS}


def display_name(person: str | None) -> str:
    """'owner' -> 'the owner'; no person -> 'the owner' (messages: "<name>'s setting")."""
    p = (person or "").strip()
    return p[:1].upper() + p[1:] if p else "the owner"


RESTRICTED = {
    "access.drive.personal": "read",
    "access.drive.work": "read",
    "access.calendar.write": False,
    "access.reminders.write": False,
    "access.contacts.write": False,
}


def digest(person: str, scope: str, values: dict) -> str:
    """Integrity hash of the snapshot (unkeyed sha256: catches damage, not forgery; see the module
    docstring)."""
    body = json.dumps(
        {"person": person, "scope": scope, "values": values},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _clean(key: str, value):
    """The value if the registry accepts it for this key, else None (skipped, logged)."""
    try:
        return REG.validate(key, value)
    except ValueError as e:
        log.warning("setting %s=%r not applied: %s", key, value, e)
        return None


def values_from_rows(rows: dict) -> dict:
    """The snapshot's values from his rows {key: decoded value}: every fixed key (row, else the
    registry default) and the autonomy/tools rows the registry accepts."""
    out: dict = {}
    for k in FIXED_KEYS:
        v = _clean(k, rows[k]) if k in rows else None
        out[k] = REG.default(k) if v is None else v
    for k, v in sorted(rows.items()):
        if k in out or not k.startswith(("autonomy.", "tools.")) or REG.lookup(k) is None:
            continue
        v = _clean(k, v)
        if v is not None:
            out[k] = v
    return out


def build(c, person: str, scope: str) -> dict:
    """Coordinator: the snapshot for (person, scope). `c` is a sqlite3 connection or the Database."""
    rows: dict = {}
    try:
        sql = "SELECT key, value FROM setting WHERE person=? AND scope=?"
        res = (
            c.execute(sql, (person, scope)).fetchall()
            if isinstance(c, sqlite3.Connection)
            else c.query(sql, (person, scope))
        )
    except sqlite3.Error:
        res = []  # an older schema without the table: defaults
    for key, raw in res:
        if not str(key).startswith(PREFIXES):
            continue
        try:
            rows[str(key)] = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("setting %s for %s/%s is not JSON; ignored", key, person, scope)
    values = values_from_rows(rows)
    return {"person": person, "scope": scope, "values": values, "sha256": digest(person, scope, values)}


def settings_scope(person: str, task_scope: str | None) -> str:
    """Where his settings rows live: `personal:<person>` for his own work (A4a's convention), the
    task's own scope otherwise (a family scope later has its own rows)."""
    s = (task_scope or "personal").strip()
    return f"personal:{person}" if s == "personal" or s.startswith("personal:") else s


def lease_snapshot(c: sqlite3.Connection, task_row, conversation) -> dict | None:
    """lease["settings"] for one task (inside lease_next's transaction), or None (no person: the
    worker keeps today's behaviour). Person from the engine row's scope, else his private chat,
    else the only person of the owner's scope. Never raises."""
    try:
        from agent_harbor.profile import person_of_scope

        scope, person = None, None
        et = c.execute("SELECT scope FROM engine_task WHERE task_id=?", (task_row["task_id"],)).fetchone()
        if et is not None:
            scope = et[0]
            person = person_of_scope(c, scope)
        if person is None and conversation is not None:
            r = c.execute(
                "SELECT person FROM profile_person WHERE telegram_user_id=?", (int(conversation["chat_id"]),)
            ).fetchone()
            person = r[0] if r else None
        if person is None:
            person = person_of_scope(c, "personal")
        if person is None:
            return None
        return build(c, person, settings_scope(person, scope))
    except Exception as e:  # noqa: BLE001 - a settings problem never blocks a lease
        log.warning("settings snapshot for task %s not built: %s", task_row["task_id"], e)
        return None


# ---- worker side -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class View:
    """The settings in force for one execution. `present`: the lease carried a snapshot; `ok`:
    its hash matched (False = RESTRICTED values, fail closed)."""

    values: dict = field(default_factory=dict)
    present: bool = False
    ok: bool = True
    problem: str = ""
    person: str = ""  # whose settings (the snapshot's person; messages use display_name)

    def drive(self, account: str) -> str:
        """full | read | off for the personal or work Drive account."""
        v = self.values.get(f"access.drive.{account}")
        return v if v in ("full", "read", "off") else "full"

    def write(self, what: str) -> bool:
        """calendar | reminders | contacts: False only when he turned writes off (True / None =
        the setup switch decides, as today)."""
        return self.values.get(f"access.{what}.write") is not False

    def autonomy(self, action_type: str) -> str | None:
        """His level for an action type, or None (executor.POLICY decides). Risky types: None."""
        if action_type in REG.RISKY_TYPES:
            return None
        v = self.values.get(f"autonomy.{action_type}")
        return v if v in REG.AUTONOMY_CHOICES.get(action_type, ()) else None

    def tool_enabled(self, name: str) -> bool:
        """False when he turned the tool off (setting false); the manifest decides otherwise."""
        return self.values.get(f"tools.{name}.enabled") is not False


DEFAULT = View()


def verify(task: dict | None) -> View:
    """Worker: check the lease's snapshot. Missing = DEFAULT (today); bad = RESTRICTED."""
    snap = (task or {}).get(LEASE_KEY)
    if snap is None:
        return DEFAULT
    problem = ""
    if not isinstance(snap, dict) or not isinstance(snap.get("values"), dict):
        problem = "settings snapshot malformed"
    else:
        person, scope, values = snap.get("person"), snap.get("scope"), snap["values"]
        if not isinstance(person, str) or not isinstance(scope, str):
            problem = "settings snapshot has no person or scope"
        elif snap.get("sha256") != digest(person, scope, values):
            problem = "settings snapshot hash does not match"
        else:
            # the worker's own check of every value (a key the registry refuses is dropped)
            return View(values=values_from_rows(values), present=True, ok=True, person=person)
    log.warning("task %s: %s; running restricted (read only)", (task or {}).get("task_id"), problem)
    who = snap.get("person") if isinstance(snap, dict) and isinstance(snap.get("person"), str) else ""
    return View(values=dict(RESTRICTED), present=True, ok=False, problem=problem, person=who)


_CURRENT: contextvars.ContextVar[View] = contextvars.ContextVar("harbor_access_view", default=DEFAULT)


def current() -> View:
    """The view of the execution this thread runs (DEFAULT outside `use`)."""
    return _CURRENT.get()


@contextlib.contextmanager
def use(task: dict | None):
    """Worker: run an engine step with the lease's verified settings (the executor reads them)."""
    token = _CURRENT.set(verify(task))
    try:
        yield _CURRENT.get()
    finally:
        _CURRENT.reset(token)


def session_env(view: View) -> dict[str, str]:
    """Env flags for a Claude session; empty for full access (today's env exactly)."""
    env: dict[str, str] = {}
    for acct, name in ENV_DRIVE.items():
        if view.drive(acct) != "full":
            env[name] = view.drive(acct)
    for what, name in ENV_WRITE.items():
        if not view.write(what):
            env[name] = "read"
    return env


def dropped_tools(view: View, names) -> set[str]:
    """Catalog / personal tool names this session must not get."""
    out = {n for n in names if not view.tool_enabled(n)}
    if view.drive("personal") == "off" and view.drive("work") == "off":
        out.add(DRIVE_TOOL)
    for what, tool in DROP_WHEN_NO_WRITE.items():
        if not view.write(what):
            out.add(tool)
    return out


def tool_note(view: View, name: str) -> str:
    """One line appended to a tool's description in the chat brief, so the model knows."""
    whose = f"{display_name(view.person)}'s setting"
    if name == DRIVE_TOOL:
        parts = [f"{a} account {view.drive(a)}" for a in ENV_DRIVE if view.drive(a) != "full"]
        if parts:
            return (
                f" ACCESS NOW ({whose}): "
                + ", ".join(parts)
                + " (read = only accounts, ls, find, read work; off = every command is refused)."
            )
    for what, tool in WRITE_TOOL.items():
        if name == tool and not view.write(what):
            return f" ACCESS NOW ({whose}): {what} is read only; create, update, delete are refused."
    return ""
