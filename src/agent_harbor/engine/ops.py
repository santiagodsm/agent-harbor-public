"""The engine operations: names, descriptions and argument models (the design notes).

Shared by the coordinator (engine/act.py validates every call against these models) and the engine
MCP server (tools/engine/server.py builds its tool list from them). Light on purpose: pydantic and
the standard library only, no database, so the MCP server can import it without being able to
touch agent.sqlite (the model never writes engine tables directly; every call goes through the
coordinator's checks).

Every model forbids unknown fields: caller, scope, owner, creator and origin are never arguments.
The coordinator decides them from the worker token, the task and the conversation (PA 2.7).
A target is named by `id` (a number) or `ref` (words such as "the insurance thing"); an ambiguous
`ref` becomes one button question to the owner (PA 7.2), never a guess.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

WATCH_SOURCES = ("mail", "web", "calendar", "reminders", "folder")  # = engine.jobs.WATCH_SOURCES
LINK_KINDS = ("email", "file", "event", "reminder", "url", "job", "telegram", "matter")
OPEN_STATES = ("open", "waiting_on_owner", "waiting_on_other", "scheduled")
PRIORITIES = ("low", "normal", "high", "urgent")

_WHEN = "ISO date or date-time, e.g. 2026-11-08 or 2026-11-08T09:00 (local time unless it has an offset)"
_EVERY = r"^[1-9][0-9]{0,6}\s*[smhd]$"


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Target(_Args):
    id: int | None = Field(default=None, ge=1, le=10**9, description="The number shown to Owner.")
    ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Words naming it when you do not know the number.",
    )

    @model_validator(mode="after")
    def _one(self):
        if (self.id is None) == (self.ref is None):
            raise ValueError("give exactly one of id or ref")
        return self


# ---- matters ---------------------------------------------------------------------------------------


class MatterCreate(_Args):
    title: str = Field(min_length=1, max_length=200)
    kind: str = Field(default="", max_length=40, description="Free label: insurance, school, bill, travel...")
    summary: str = Field(default="", max_length=2000)
    next_action: str = Field(default="", max_length=300)
    next_action_at: str | None = Field(default=None, max_length=40, description=_WHEN)
    due_at: str | None = Field(default=None, max_length=40, description=_WHEN)
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    state: Literal["open", "waiting_on_owner", "waiting_on_other", "scheduled"] = "open"


class MatterUpdate(_Target):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    kind: str | None = Field(default=None, max_length=40)
    summary: str | None = Field(default=None, max_length=2000)
    next_action: str | None = Field(default=None, max_length=300)
    next_action_at: str | None = Field(default=None, max_length=40, description=_WHEN)
    due_at: str | None = Field(default=None, max_length=40, description=_WHEN)
    priority: Literal["low", "normal", "high", "urgent"] | None = None
    state: Literal["open", "waiting_on_owner", "waiting_on_other", "scheduled"] | None = None


class MatterClose(_Args):
    """Task 0132 (WP3 3.6): closing needs the matter's number, never words (a fuzzy title
    match can close the wrong one). matter_list shows the numbers."""

    id: int = Field(
        ge=1, le=10**9, description="The matter's number (from matter_list or its card). Required."
    )
    outcome: Literal["done", "dropped"] = "done"
    note: str = Field(default="", max_length=500)


class MatterLink(_Target):
    kind: Literal["email", "file", "event", "reminder", "url", "job", "telegram", "matter"]
    target: str = Field(
        min_length=1, max_length=500, description="Message-ID, catalog file id, URL, job number..."
    )
    label: str = Field(default="", max_length=200)


class MatterList(_Args):
    state: Literal["open", "closed", "all"] = "open"
    query: str | None = Field(default=None, max_length=200)


# ---- watchers and jobs -----------------------------------------------------------------------------


class WatchCreate(_Args):
    title: str = Field(min_length=1, max_length=200)
    source: Literal["mail", "web", "calendar", "reminders", "folder"]
    every: str = Field(pattern=_EVERY, description="How often: 5m, 6h, 1d (mail at most every 5m, web 6h).")
    settings: dict = Field(
        default_factory=dict,
        description="Source settings, e.g. {'from_domain': 'insurer.com', 'subject_has': 'claim'}"
        " or {'url': ...}.",
    )


class WatchUpdate(_Target):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    every: str | None = Field(default=None, pattern=_EVERY)
    settings: dict | None = None


class JobCreate(_Args):
    kind: Literal["run", "remind", "wake"]
    title: str = Field(min_length=1, max_length=200)
    schedule: str = Field(
        min_length=1,
        max_length=100,
        description="'at 2026-11-08T09:00', 'every 1d', or 'cron 0 16 * * 4' (Thursdays 16:00).",
    )
    brief: str = Field(
        default="", max_length=4000, description="What to do on each run (kind run) or the text."
    )
    matter_id: int | None = Field(default=None, ge=1)
    catch_up: Literal["once", "skip"] = "once"
    settings: dict = Field(
        default_factory=dict,
        description="kind run only, to read a web page on each run: {'url': ..., optional 'region':"
        " {'id': ...}, 'pdfs': true, 'category': 'family'}. No logins (Owner adds those).",
    )


class JobUpdate(_Target):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    schedule: str | None = Field(default=None, min_length=1, max_length=100)
    brief: str | None = Field(default=None, max_length=4000)


class JobList(_Args):
    status: Literal["active", "all"] = "active"
    kind: Literal["watch", "run", "remind", "wake"] | None = None


# ---- reminders and rules ---------------------------------------------------------------------------


class ReminderSet(_Args):
    text: str = Field(min_length=1, max_length=500)
    at: str = Field(min_length=1, max_length=40, description=_WHEN)
    matter_id: int | None = Field(default=None, ge=1)


class ReminderCancel(_Args):
    id: int = Field(ge=1)


class RuleAdd(_Args):
    """W22 (PA 4.4): a correction becomes a standing rule. The coordinator validates condition and
    effect per domain (engine/rules.py); caller, scope, owner and creator are never arguments."""

    domain: Literal["engine", "files"] = Field(
        description="engine: emails and matters (what to ignore, priority, autonomy, calendar, label); "
        "files: where uploaded files are filed."
    )
    condition: dict = Field(
        description="engine keys: sender (one address), sender_domain, subject_has (1-5 words), "
        "matter_kind, action_type. files keys: ext (pdf), name_like (lowercase name with * for any "
        "part, e.g. 'statement_*'), topic_id. Every key given must hold."
    )
    effect: dict = Field(
        description="engine: {'do': 'ignore'|'priority'|'autonomy'|'calendar'|'label'|'note', "
        "'value': ...} (autonomy can only make you more careful; risky actions always ask). "
        "files: {'category': 'finance', 'subject': 'chase-bank' (optional), 'tags': [...] (optional)}."
    )
    plain: str = Field(
        min_length=1, max_length=200, description="The rule in one plain line, as you tell Owner."
    )
    source: str = Field(
        default="", max_length=300, description="The correction it comes from (his words, the item)."
    )


class RuleList(_Args):
    domain: Literal["engine", "files", "alerts", "all"] = "all"


# ---- the owner's profile (task 0070) -----------------------------------------------------------------

PROFILE_SECTIONS = (
    "identity", "voice_en", "voice_es", "work_email", "personal_email", "chat", "family", "long_form",
    "do", "dont", "signoffs", "preferences",
)  # = agent_harbor.profile.SECTION_KEYS (checked by a test)


class ProfileShow(_Args):
    pass


class ProfilePropose(_Args):
    """A change to the owner's profile that he asked for ("forget X", "change Y"). It is only
    PROPOSED: Pilot posts a card and nothing changes until he taps Approve."""

    change: Literal["add", "remove", "replace"]
    section: Literal[
        "identity", "voice_en", "voice_es", "work_email", "personal_email", "chat", "family", "long_form",
        "do", "dont", "signoffs", "preferences",
    ]
    text: str = Field(default="", max_length=300, description="The new line (add, replace). One short line.")
    old_text: str = Field(
        default="", max_length=300, description="The current line it removes or replaces (from profile_show)."
    )
    reason: str = Field(default="", max_length=300, description="What he said, in one plain line.")


class ProfileCorrection(_Args):
    """He corrected how you wrote something for him ("I wouldn't say it like that")."""

    note: str = Field(
        min_length=1, max_length=1000, description="His words: what was wrong or how he says it."
    )
    draft_excerpt: str = Field(
        default="", max_length=1500, description="The part of your draft he corrected, if any."
    )


# ---- task 0142: Shelly starts a reviewed code change herself ------------------------------------------


class DevRequest(_Args):
    """A reviewed code change (a dev task) Shelly starts herself when only a code change gives her
    what the request needs (a missing tool or access, a bug). Never ask the owner to type /dev."""

    objective: str = Field(
        min_length=10,
        max_length=2000,
        description="What the change must do and why (the request it unblocks), in plain words.",
    )
    project: str = Field(
        default="agent-harbor",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
        description="A registered harbor repo; agent-harbor for Agent Harbor itself.",
    )
    continues_task: int | None = Field(
        default=None,
        ge=1,
        le=10**9,
        description=(
            "The number of an earlier code change Owner already approved that stopped before it "
            "landed (interrupted, failed, outcome unknown). Continuing it needs no new approval: the "
            "change keeps the approved objective; your objective text is kept as notes on where it "
            "stopped. Leave empty for anything new."
        ),
    )


# ---- internal (undo only; never offered to a model) --------------------------------------------------


class _SetJobStatus(_Args):
    id: int
    status: Literal["active", "paused", "cancelled", "failing", "done"]


class _RestoreJob(_Args):
    id: int
    title: str
    schedule: str
    brief: str
    config: dict


class _RestoreMatter(_Args):
    id: int
    fields: dict


class _RestoreReminder(_Args):
    id: int


class _RestoreRule(_Args):
    id: int


class _UndoMacWrite(_Args):
    id: int  # engine_action id of a family reminder/event (review fix: tell with [Undo])


# name -> (model, mutating, description). Order = the tool list order.
PUBLIC: dict[str, tuple[type[BaseModel], bool, str]] = {
    "matter_create": (MatterCreate, True, "Open a matter Shelly owns until it is done."),
    "matter_update": (MatterUpdate, True, "Change a matter's title, next action, dates, priority or state."),
    "matter_close": (
        MatterClose,
        True,
        "Close a matter as done or dropped (history is kept). Needs its number (matter_list); never guess.",
    ),
    "matter_link": (MatterLink, True, "Attach an email, file, event, URL or job to a matter."),
    "matter_list": (MatterList, False, "List matters (open by default)."),
    "watch_create": (WatchCreate, True, "Start watching a source (a 'watch' job)."),
    "watch_update": (WatchUpdate, True, "Change how often or what a watcher checks."),
    "job_create": (JobCreate, True, "Create a scheduled run, a reminder job or a matter wake-up."),
    "job_update": (JobUpdate, True, "Change a job's schedule, title or brief."),
    "job_pause": (_Target, True, "Pause a job or watcher."),
    "job_resume": (_Target, True, "Resume a paused or failing job or watcher."),
    "job_cancel": (_Target, True, "Cancel (remove) a job or watcher."),
    "job_list": (JobList, False, "List jobs and watchers (active by default)."),
    "reminder_set": (ReminderSet, True, "Remind Owner at a time (Telegram)."),
    "reminder_cancel": (ReminderCancel, True, "Cancel a pending reminder."),
    "rule_add": (
        RuleAdd,
        True,
        "Turn Owner's correction into a standing rule (no need to ask him first); tell him the "
        "rule in one line, he gets [Undo].",
    ),
    "rule_remove": (_Target, True, "Remove a standing rule (by number, or words from its text)."),
    "rule_list": (RuleList, False, "List the standing rules with their hit counts."),
    "dev_request": (
        DevRequest,
        True,
        "Start a reviewed code change yourself (another agent reviews it, tests gate the merge) when "
        "the request needs something only a code change gives (a missing tool or access, a bug). "
        "He approves starting it with one tap on the card this posts (end your turn after it asks). "
        "Never ask Owner to type /dev or to go to another chat. Finish his request when it lands. "
        "To finish an approved change that stopped before it landed, pass continues_task (its number) "
        "or the same objective: no second approval.",
    ),
    "profile_show": (ProfileShow, False, "Show Owner's profile (how he writes and what he prefers)."),
    "profile_propose": (
        ProfilePropose,
        True,
        "Propose a change to Owner's profile when he asks to change or forget something in it. He "
        "approves it with one tap on the card Pilot posts; never put secrets in it.",
    ),
    "profile_correction": (
        ProfileCorrection,
        True,
        "Record that Owner corrected how you wrote something for him; the weekly profile review "
        "learns from it.",
    ),
}
INTERNAL: dict[str, type[BaseModel]] = {
    "_set_job_status": _SetJobStatus,
    "_restore_job": _RestoreJob,
    "_restore_matter": _RestoreMatter,
    "_restore_reminder": _RestoreReminder,
    "_restore_rule": _RestoreRule,
    "_undo_mac_write": _UndoMacWrite,
}
UNAVAILABLE: dict[str, str] = {}  # operations listed but refused (rules arrived with W22: none left)


# ---- awareness ops (task 0077 P1): each owned by an agent_harbor.awareness module ------------------
#
# The owning module (a package of the awareness night) fills its ops without editing this file:
#   AVAILABLE_OPS: frozenset[str]            the ops it has filled (empty: "not available yet")
#   ARGS: dict[str, type[BaseModel]]          argument models (missing: _Pending, any object)
#   engine_op(desk, ctx, op, args)            read op -> (text, data); mutating op -> the plan dict
#                                             EngineDesk._perform takes (payload, decision, run, ...)
# Owner modules stay importable without a database (this MCP server imports them to list tools).


class _Pending(_Args):
    """Arguments of an awareness op whose owner has not defined them yet (never listed to a model)."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)


_AW = "agent_harbor.awareness."
# name -> (owner module, mutating, description)
DELEGATED: dict[str, tuple[str, bool, str]] = {
    "memory_add": (_AW + "memory", True, "Remember one line about Owner or his people."),
    "memory_update": (_AW + "memory", True, "Change a remembered line (the old one is kept as history)."),
    "memory_forget": (_AW + "memory", True, "Forget a remembered line."),
    "memory_confirm": (_AW + "memory", True, "Mark a remembered line as confirmed by Owner."),
    "memory_list": (_AW + "memory", False, "List what is remembered (by kind or subject)."),
    "memory_search": (_AW + "memory", False, "Search what is remembered."),
    "instruction_propose": (_AW + "instructions", True, "Propose a standing instruction (he approves it)."),
    "instruction_list": (_AW + "instructions", False, "List the standing instructions."),
    "instruction_pause": (_AW + "instructions", True, "Pause a standing instruction."),
    "instruction_remove": (_AW + "instructions", True, "Remove a standing instruction."),
    "setting_propose": (_AW + "settings", True, "Propose a settings change (he approves it)."),
    "setting_show": (_AW + "settings", False, "Show the effective settings."),
    "tracker_create": (_AW + "trackers", True, "Start tracking a topic (a living note)."),
    "tracker_update": (_AW + "trackers", True, "Change a tracker's brief, sources or nudges."),
    "tracker_pause": (_AW + "trackers", True, "Pause a tracker."),
    "tracker_resume": (_AW + "trackers", True, "Resume a paused tracker."),
    "tracker_archive": (_AW + "trackers", True, "Archive a tracker."),
    "tracker_list": (_AW + "trackers", False, "List trackers."),
    "tracker_show": (_AW + "trackers", False, "Show a tracker's note and entries."),
    "tracker_refresh": (_AW + "trackers", True, "Refresh a tracker now."),
    "tracker_answer": (_AW + "trackers", True, "Record Owner's verdict on tracker entries."),
    "reminder_add": (_AW + "list_routing", True, "Add an item to the right Reminders list."),
    "data_map_show": (_AW + "data_map", False, "Show what each list and calendar is for."),
    "data_map_fix": (_AW + "data_map", True, "Correct what a list or calendar is for."),
}
# ---- the 2026-10-29 night (task 0099 N0): one owner module per package, same contract as above.
# Each answers "not available yet" until its package adds the op to its AVAILABLE_OPS. Enablement
# per agent and scope is the engine manifest's "ops" section (tools/engine/manifest.json).
_AH = "agent_harbor."
DELEGATED.update(
    {
        # F1 0100: failure records (Shelly and Inky)
        "failure_list": (_AH + "failures", False, "List recent failed runs in this scope (plain words)."),
        "failure_get": (_AH + "failures", False, "Show one failure record: what was tried, why it failed."),
        # F3 0102: job self-repair
        "job_repair_list": (_AH + "job_repair", False, "List job repairs (proposed, applied, undone)."),
        "job_repair_run": (_AH + "job_repair", True, "Diagnose a failing job now and propose one repair."),
        "job_repair_undo": (_AH + "job_repair", True, "Undo an applied job repair."),
        # X1 0103: mail actions
        "mail_auth": (_AH + "mail_actions", False, "Is an email legitimate or spam? (no action)"),
        "mail_block_list": (_AH + "mail_actions", False, "List the blocked senders."),
        "mail_junk": (_AH + "mail_actions", True, "Move an email to Junk (Owner gets [Undo])."),
        "mail_unjunk": (_AH + "mail_actions", True, "Move an email from Junk back to the Inbox."),
        "mail_block": (_AH + "mail_actions", True, "Block a sender: their mail goes to Junk ([Undo])."),
        "mail_unblock": (_AH + "mail_actions", True, "Unblock a sender."),
        "mail_unsubscribe": (
            _AH + "mail_actions",
            True,
            "Unsubscribe from a legitimate sender's list (never for spam; the safety rule decides how).",
        ),
        "mail_delete": (_AH + "mail_actions", True, "Move an email to Trash (always asks Owner first)."),
        # task 0143: the exact text and recipient of proposed/failed texts and emails (read only)
        "outbound_list": (
            _AH + "outbound_view",
            False,
            "List the texts and emails you proposed to send (exact text, recipient, his answer, and "
            "whether it was sent, not sent or unknown). Use it before saying you lack a copy.",
        ),
        # M2 0108 / M4 0109: text messages
        "texts_list": (_AH + "messages", False, "List texts needing a reply, spam suspects, muted chats."),
        "text_mute": (_AH + "messages", True, "Mute a text chat on Agent Harbor's side ([Undo])."),
        "text_unmute": (_AH + "messages", True, "Unmute a text chat."),
        "text_mark_handled": (_AH + "messages", True, "Mark a text chat as handled (closes 'needs reply')."),
        "text_send": (_AH + "messages_send", True, "Send a text (always an approval card first)."),
        # S1 0112: school brief
        "school_status": (_AH + "school", False, "Show each child's school sources, grade and last brief."),
        "school_brief_show": (_AH + "school", False, "Show the latest school brief for a child."),
        "school_check": (_AH + "school", True, "Check the school sources for a child now."),
        # S2 0113: flights and reservations
        "trip_list": (_AH + "travel", False, "List upcoming trips and reservations."),
        "trip_show": (_AH + "travel", False, "Show one trip: segments, reservations, check-in."),
        "fare_watch_list": (_AH + "travel", False, "List fare watches."),
        "fare_watch_create": (_AH + "travel", True, "Watch a fare (route, dates, target); never books."),
        "fare_watch_cancel": (_AH + "travel", True, "Stop a fare watch."),
        # S3 0114: subscriptions
        "subscription_list": (_AH + "subscriptions", False, "List subscriptions found in receipts."),
        "subscription_answer": (
            _AH + "subscriptions",
            True,
            "Record Owner's answer on an uncertain subscription candidate.",
        ),
        # S4 0115: Family Action Tracker
        "action_list": (_AH + "action_tracker", False, "List tracked actions (open by default)."),
        "action_show": (_AH + "action_tracker", False, "Show one tracked action with its history."),
        "action_create": (_AH + "action_tracker", True, "Track an action: who asked, who owns it, when due."),
        "action_update": (_AH + "action_tracker", True, "Change a tracked action's next step, due or owner."),
        "action_cancel": (_AH + "action_tracker", True, "Cancel a tracked action."),
        # 0127: selfheal incidents (Shelly; Inky once it has the engine tool). Close needs evidence.
        "incident_list": (_AH + "incidents", False, "List the open selfheal incidents (#N, service, title)."),
        "incident_close": (
            _AH + "incidents",
            True,
            "Close an incident you verified is resolved: give the evidence you checked and a reason. "
            "Then tell Owner 'closed #N: reason'. Never ask him to close it.",
        ),
        # W1 0121: weather (Shelly and Inky)
        "weather_get": (_AH + "weather", False, "Weather now, a forecast or alerts for a place or home."),
    }
)
for _name, (_mod, _mutating, _desc) in DELEGATED.items():
    PUBLIC[_name] = (_Pending, _mutating, _desc)


def owner_module(op: str):
    """The awareness module that owns `op` (imported on demand), or None."""
    import importlib

    if op not in DELEGATED:
        return None
    try:
        return importlib.import_module(DELEGATED[op][0])
    except ImportError:
        return None


def args_model(op: str) -> type[BaseModel]:
    if op in DELEGATED:
        mod = owner_module(op)
        model = (getattr(mod, "ARGS", None) or {}).get(op) if mod is not None else None
        return model if isinstance(model, type) and issubclass(model, BaseModel) else _Pending
    return PUBLIC[op][0]


def available(op: str) -> bool:
    """Listed to the model and accepted: known, not refused, and (awareness ops) filled by its owner."""
    if op not in PUBLIC or op in UNAVAILABLE:
        return False
    if op in DELEGATED:
        mod = owner_module(op)
        return mod is not None and op in getattr(mod, "AVAILABLE_OPS", ())
    return True


def _ops_policy() -> dict:
    """The engine manifest's "ops" section: {op pattern: {"agents": [...], "scopes": [...]}}.
    Read once per process (the manifest ships with the code). Unreadable: {} (no extra limits)."""
    global _POLICY
    if _POLICY is None:
        import json
        from pathlib import Path

        _POLICY = {}
        # = worker/catalog.default_root (not imported: the coordinator side never imports the
        # worker, CLAUDE.md Rule 1): the packaged catalog, else the source checkout's tools/
        here = Path(__file__).resolve()
        cands = (here.parents[1] / "catalog_data" / "tools", here.parents[3] / "tools")
        found = [c / "engine" / "manifest.json" for c in cands]
        mf = next((f for f in found if f.is_file()), None)
        try:
            m = json.loads(mf.read_text(encoding="utf-8")) if mf else {}
            for pat, rule in (m.get("ops") or {}).items():
                if isinstance(rule, dict) and not pat.startswith("_"):
                    _POLICY[pat] = (
                        tuple(str(x) for x in rule.get("agents") or ()),
                        tuple(str(x) for x in rule.get("scopes") or ()),
                    )
        except (OSError, ValueError, AttributeError):
            _POLICY = {}
    return _POLICY


_POLICY: dict | None = None


def op_enabled(op: str, agent_names, scope: str, policy: dict | None = None) -> bool:
    """Per agent and scope (handoff section 4: enabled in the catalog, never an agent branch). An
    op matched by a manifest pattern needs one of `agent_names` and `scope` to match that pattern's
    lists (fnmatch); an op matched by none is governed by the engine tool's own enablement."""
    import fnmatch

    pol = _ops_policy() if policy is None else policy
    names = [str(n) for n in agent_names]
    for pat, (agents, scopes) in pol.items():
        if fnmatch.fnmatchcase(op, pat):
            return any(fnmatch.fnmatchcase(n, a) for n in names for a in agents) and any(
                fnmatch.fnmatchcase(scope or "", s) for s in scopes
            )
    return True


def input_schema(op: str) -> dict:
    """JSON schema for the MCP tool list (pydantic's, minus titles)."""
    schema = args_model(op).model_json_schema()
    schema.pop("title", None)
    for p in schema.get("properties", {}).values():
        p.pop("title", None)
    schema.setdefault("type", "object")
    return schema
