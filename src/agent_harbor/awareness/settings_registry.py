"""The settings registry (the design notes; task 0077 P1, owner A4a 0081).

Code, not data: only registered keys exist. Every key of design 7.1 except `work.*`. A key with a
placeholder (`agent.<id>.name`, `autonomy.<action_type>`, `tools.<name>.enabled`) is matched by
`lookup`. `default` is the value when no row exists; `None` with a `source` means "the existing
place decides" (agents.json, executor.POLICY, the switch file, the manifest...), which the reader
of that key keeps using until A4a wires it.

Task 0081 (A4a): `writable(key)` says which keys can be changed from Telegram; `validate` refuses
Haiku for any `models.*` key with a one-line reason, and an agent name must be one word (it is
also an alias: "luna: ...").

Task 0085 (A4b): `access.*`, `autonomy.*` and `tools.*` are writable now that they are enforced
(awareness/access.py, design 7.4), except `access.mail.accounts` (no enforcement point yet). Risky
action types stay `ask` in code: `autonomy.send_reply` / `autonomy.ask` are refused with a reason,
and only the types with a real choice (AUTONOMY_CHOICES) can change. The write switches default
to true = "the setup file engine-connectors.json decides" (off there still wins). The core tools
`engine` and `ask` cannot be turned off (the approval path lives there).

Task 0099 (N0 of the 2026-10-29 night): access.messages.*, messages.*,
browser.*, school.*, travel.*, subscriptions.*, weather.* and the autonomy keys of the mail
actions and texts; `autonomy.mail_delete` and `autonomy.text_reply` are risky (fixed `ask`).
A new kind `latlon` ({"lat", "lon", "label"}) holds weather.home.

Standard library only (the worker and the MCP server may import it).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from agent_harbor.awareness import models as M

_HHMM = r"([01][0-9]|2[0-3]):[0-5][0-9]"
_WEEKDAY_TIME = re.compile(r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) " + _HHMM)


@dataclass(frozen=True)
class Key:
    key: str  # exact key, or a pattern with one <placeholder> part
    kind: str  # text | emoji | enum | time | time_range | weekday_time | int | bool | list | tz | latlon
    default: object  # value when no row exists (None: `source` decides)
    source: str  # where today's default comes from
    risk: str  # cosmetic | behaviour | access | cost
    effect: str  # where it takes effect (design 7.1 "Effect")
    choices: tuple = ()  # enum values
    bounds: tuple = ()  # (lo, hi) for int; (min_len, max_len) for text
    readers: tuple[str, ...] = field(default_factory=tuple)

    def matches(self, key: str) -> bool:
        if "<" not in self.key:
            return key == self.key
        parts = re.split(r"<[a-z_]+>", self.key)
        pat = r"[a-z0-9][a-z0-9_:-]{0,63}".join(re.escape(p) for p in parts)
        return re.fullmatch(pat, key) is not None


def _k(key, kind, default, source, risk, effect, **kw) -> Key:
    return Key(key, kind, default, source, risk, effect, **kw)


KEYS: tuple[Key, ...] = (
    _k(
        "agent.<id>.name",
        "text",
        None,
        "agents.json",
        "cosmetic",
        "reply prefix, Pilot lines, brief A",
        bounds=(1, 24),
    ),
    _k("agent.<id>.emoji", "emoji", None, "agents.json", "cosmetic", "reply prefix, Pilot lines"),
    _k("agent.<id>.role", "text", None, "agents.json", "cosmetic", "brief section A", bounds=(1, 200)),
    _k("coordinator.name", "text", None, "agents.json", "cosmetic", "Pilot's signature", bounds=(1, 24)),
    _k("coordinator.emoji", "emoji", None, "agents.json", "cosmetic", "Pilot's signature"),
    _k(
        "tone",
        "text",
        "short, plain, no filler",
        "design 7.1",
        "behaviour",
        "brief section A",
        bounds=(1, 200),
    ),
    _k(
        "language",
        "enum",
        "auto",
        "design 7.1",
        "behaviour",
        "brief A, morning brief",
        choices=("auto", "es", "en"),
    ),
    _k("timezone", "tz", None, "the machine's zone", "behaviour", "schedules, briefs"),
    _k("quiet_hours", "time_range", "22:00-07:00", "engine/matters.py", "behaviour", "attention policy"),
    _k("morning_brief.time", "time", "07:30", "gateway/matters_topic.py", "behaviour", "today summary (6.3)"),
    _k(
        "morning_brief.mode",
        "enum",
        "model",
        "design 7.1",
        "cost",
        "today summary (6.3)",
        choices=("model", "code", "off"),
    ),
    _k("week_brief.time", "weekday_time", "Sun 17:00", "design 6.3", "behaviour", "week summary (6.3)"),
    _k(
        "weekly_review.time",
        "weekday_time",
        "Sun 18:00",
        "engine/review.py",
        "behaviour",
        "weekly review (6.6)",
    ),
    _k("push.max_per_hour", "int", 4, "design 6.2", "behaviour", "attention policy", bounds=(0, 60)),
    # task 0133 (WP4, chat design 3.8): default 12 -> 4
    _k("push.max_per_day", "int", 4, "design 6.2", "behaviour", "attention policy", bounds=(0, 500)),
    _k("push.pushover_copy", "bool", True, "design 6.2 (true for `now`)", "behaviour", "attention policy"),
    # task 0099 (N0): the 2026-10-29 night's action types, ahead of the pattern so their defaults
    # are found first. mail_delete and text_reply are risky (RISKY_TYPES): fixed `ask`.
    _k(
        "autonomy.mail_junk",
        "enum",
        "tell",
        "handoff 2026-10-29 item 2 (tell + [Undo])",
        "access",
        "mail actions (X1)",
        choices=("silent", "tell"),
    ),
    _k(
        "autonomy.mail_block",
        "enum",
        "tell",
        "handoff 2026-10-29 item 2 (tell + [Undo])",
        "access",
        "mail actions (X1)",
        choices=("silent", "tell"),
    ),
    _k(
        "autonomy.mail_delete",
        "enum",
        "ask",
        "handoff 2026-10-29 item 2 (always an approval card)",
        "access",
        "mail actions (X1); fixed ask",
        choices=("ask",),
    ),
    _k(
        "autonomy.text_reply",
        "enum",
        "ask",
        "messages design 9 (risky item 1)",
        "access",
        "text sends (M4); fixed ask",
        choices=("ask",),
    ),
    _k(
        "autonomy.mute_chat",
        "enum",
        "silent",
        "messages design 9",
        "access",
        "texts executor (M2)",
        choices=("silent", "tell"),
    ),
    _k(
        "autonomy.mark_handled",
        "enum",
        "silent",
        "messages design 9",
        "access",
        "texts executor (M2)",
        choices=("silent", "tell"),
    ),
    _k(
        "autonomy.<action_type>",
        "enum",
        None,
        "engine/executor.py POLICY",
        "access",
        "executor; risky types fixed ask",
        choices=("silent", "tell", "ask"),
    ),
    _k(
        "access.drive.personal",
        "enum",
        "full",
        "task 0063",
        "access",
        "catalog + risky hook",
        choices=("full", "read", "off"),
    ),
    _k(
        "access.drive.work",
        "enum",
        "full",
        "task 0063",
        "access",
        "catalog + risky hook",
        choices=("full", "read", "off"),
    ),
    _k("access.mail.accounts", "list", None, "the mail allowlist", "access", "probe and catalog"),
    _k(
        "access.calendar.write",
        "bool",
        True,
        "engine-connectors.json (true = the setup file decides)",
        "access",
        "executor + catalog",
    ),
    _k(
        "access.reminders.write",
        "bool",
        True,
        "engine-connectors.json (true = the setup file decides)",
        "access",
        "executor + catalog",
    ),
    _k(
        "access.contacts.write",
        "bool",
        True,
        "contacts-write tool + helper setup",
        "access",
        "executor + catalog",
    ),
    _k(
        "tools.<name>.enabled", "bool", None, "tools/<name>/manifest.json", "access", "worker session prepare"
    ),
    # task 0089 (A2c): Shelly may add items to this Reminders list (design 5A.2; one tap per list)
    _k(
        "reminders.list.<slug>.write",
        "bool",
        False,
        "design 5A.2 (only default/family before)",
        "access",
        "reminder_add routing + harbor-mac targets extra",
    ),
    # task 0143b: the per-list daily limit (task 13826, reminders.list.<slug>.max_per_day) and the
    # engine's daily caps (budget.runs / budget.usd) and turn limits (limits.max_turns.*) are gone:
    # no caps on agent work (the owner, 2026-11-16). The only budget key is budget.api_monthly_usd.
    *(
        _k(M.setting_key(role), "enum", r.default, "design 8A.2", "cost", r.step, choices=M.ALLOWED)
        for role, r in M.ROLES.items()
    ),
    # task 0136 (WP7, chat design 7.3): the direct API fast path's monthly budget (the only dollar
    # guard: direct Anthropic API spend only, never subscription runs; the shared key has no Console
    # limit) and the monthly API credit shown on the usage page. USD.
    # task 0141: /model, the chat model for every chat turn (fast path and subscription path).
    # auto = Sonnet 5.5 with Opus 5.5 for hard turns (design 5.2). Never Haiku.
    _k(
        "chat.model",
        "enum",
        "auto",
        "worker/router.py (auto)",
        "cost",
        "chat turns: fast path role and the CLI path's --model",
        choices=("auto", "sonnet", "opus"),
    ),
    _k(
        "budget.api_monthly_usd",
        "int",
        100,
        "usage/budget.py DEFAULT_API_MONTHLY_USD",
        "cost",
        "fast path budget guard: 80% Pushover, 100% chat falls back to the CLI path",
        bounds=(0, 10_000),
    ),
    _k(
        "budget.api_monthly_credit_usd",
        "int",
        100,
        "usage/budget.py DEFAULT_CREDIT_USD",
        "cost",
        "usage page credits panel (0 = no monthly API credit)",
        bounds=(0, 10_000),
    ),
    # ---- task 0099 (N0): the 2026-10-29 night (handoff sections 3 and 10.4) ----------------------
    # text messages (messages design 9 with the handoff section 3 defaults: everything on)
    _k(
        "access.messages.read",
        "enum",
        "on",
        "handoff 2026-10-29 section 3 (on once messages_schema passes)",
        "access",
        "messages watcher + harbor-messages read",
        choices=("on", "off"),
    ),
    _k(
        "access.messages.send",
        "bool",
        True,
        "handoff 2026-10-29 section 3 (fails closed until the helper grant)",
        "access",
        "harbor-messages send; turned off by the post-send guard",
    ),
    _k("access.messages.groups", "bool", True, "handoff 2026-10-29 section 3", "access", "group replies"),
    _k("access.messages.sms", "bool", True, "handoff 2026-10-29 section 3", "access", "SMS/RCS sends"),
    _k(
        "messages.reply_nudge_h",
        "int",
        3,
        "messages design 9",
        "behaviour",
        "needs-reply nudge",
        bounds=(1, 24),
    ),
    _k(
        "messages.important",
        "list",
        [],
        "messages design 9 (he picks)",
        "behaviour",
        "no batching wait; nudge after 1 h",
    ),
    _k("messages.mute", "list", [], "messages design 7.2", "behaviour", "muted chats skip triage"),
    # browser (browser design 7.5, 9, decision 4)
    _k("browser.watch_card", "bool", True, "browser design 7.5", "behaviour", "the quiet [Watch] card"),
    _k(
        "browser.shots_keep_days",
        "int",
        7,
        "browser design 9 / decision 4",
        "behaviour",
        "screenshot retention (reaper)",
        bounds=(1, 7),
    ),
    # specialists (handoff item 5)
    _k(
        "school.stale_days",
        "int",
        14,
        "N0 0099 (status notice threshold)",
        "behaviour",
        "missing / stale issue notice",
        bounds=(1, 60),
    ),
    _k(
        "travel.checkin_hours",
        "int",
        24,
        "handoff 2026-10-29 item 5 S2",
        "behaviour",
        "check-in nudge",
        bounds=(1, 72),
    ),
    _k(
        "subscriptions.renewal_days.monthly",
        "int",
        3,
        "handoff 2026-10-29 item 5 S3",
        "behaviour",
        "renewal signal (monthly and shorter)",
        bounds=(1, 30),
    ),
    _k(
        "subscriptions.renewal_days.annual",
        "int",
        14,
        "handoff 2026-10-29 item 5 S3",
        "behaviour",
        "renewal signal (annual)",
        bounds=(1, 60),
    ),
    # weather (handoff item 7)
    _k(
        "weather.home",
        "latlon",
        None,
        "memory home note or his Contacts card, geocoded once",
        "behaviour",
        "home weather, alerts",
    ),
    _k(
        "weather.contact_ua",
        "text",
        None,
        "the iCloud address used for mail",
        "behaviour",
        "api.weather.gov User-Agent contact",
        bounds=(3, 200),
    ),
    _k(
        "memory.auto_learn",
        "enum",
        "on",
        "design 2.3 b",
        "behaviour",
        "learning after conversations",
        choices=("on", "off"),
    ),
)


def lookup(key: str) -> Key | None:
    """The registry entry for a concrete key, or None (not a setting)."""
    if not isinstance(key, str) or key.startswith("work."):
        return None
    for k in KEYS:
        if k.matches(key):
            return k
    return None


def default(key: str):
    """The registry default for a key. Raises KeyError for an unregistered key."""
    k = lookup(key)
    if k is None:
        raise KeyError(key)
    return k.default


# Keys without an enforcement point yet (A4b, design 7.4); work.* is out of the registry entirely.
NOT_YET = ("access.mail.",)
# Action types that always ask, whatever the settings (executor.POLICY "ask"; design 9).
RISKY_TYPES = frozenset({"send_reply", "ask", "mail_delete", "text_reply"})  # 0099: + mail, texts
# The levels he may pick per action type. A type missing here is fixed in executor.POLICY: only
# reminders and events have a real choice (the coordinator accepts silent and tell for them; there
# is no approval step that could carry out an approved reminder, so `ask` is not offered).
AUTONOMY_CHOICES: dict[str, tuple[str, ...]] = {
    "reminder": ("silent", "tell"),
    "calendar_event": ("silent", "tell"),
    # task 0099 (N0): mail actions (X1) and texts (M2) with a real choice
    "mail_junk": ("silent", "tell"),
    "mail_block": ("silent", "tell"),
    "mute_chat": ("silent", "tell"),
    "mark_handled": ("silent", "tell"),
}
AUTONOMY_FIXED = {
    "send_reply": "sending an email always asks you first (risky item 1); that cannot be changed",
    "ask": "a question for you is always asked; that cannot be changed",
    "matter_open": "a new matter is always told to you; that cannot be changed",
    "draft_reply": "drafts are only saved, never sent; there is nothing to change",
    "ignore": "ignoring an email has no level to change",
    "mail_delete": "deleting an email always asks you first; that cannot be changed",
    "text_reply": "sending a text always asks you first (risky item 1); that cannot be changed",
}
CORE_TOOLS = ("engine", "ask")  # the engine ops and Ask-the owner: the approval path itself
HAIKU_REASON = "Haiku is not allowed: every model step runs on Sonnet or Opus (model policy, 2026-10-28)"
_NAME_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,23}")


def writable(key: str) -> str | None:
    """None when the key can be changed now, else the plain reason it cannot."""
    if lookup(key) is None:
        return f"{key} is not a setting"
    if key.startswith(NOT_YET):
        return f"{key} cannot be changed from Telegram yet (it is not enforced yet)"
    return None


def validate(key: str, value) -> object:
    """The value cleaned, or ValueError with a plain reason. A4a calls it before proposing."""
    k = lookup(key)
    if k is None:
        raise ValueError(f"{key} is not a setting")
    if key.startswith("models.") and "haiku" in str(value).lower():
        raise ValueError(HAIKU_REASON)
    if (key.endswith(".name") and key.startswith(("agent.", "coordinator."))) and (
        not isinstance(value, str) or not _NAME_WORD.fullmatch(value.strip())
    ):
        raise ValueError(f"{key} must be one word of 1-24 letters or digits (it is also how you address it)")
    if key.startswith("autonomy."):
        typ = key.split(".", 1)[1]
        if typ in AUTONOMY_FIXED or typ in RISKY_TYPES:
            raise ValueError(AUTONOMY_FIXED.get(typ, f"{typ} always asks you first"))
        if typ not in AUTONOMY_CHOICES:
            raise ValueError(f"{typ} is not an action type (only {', '.join(AUTONOMY_CHOICES)} can change)")
        if value not in AUTONOMY_CHOICES[typ]:
            raise ValueError(f"{key} must be one of {', '.join(AUTONOMY_CHOICES[typ])}")
        return value
    if key.startswith("tools.") and value is False and key.split(".")[1] in CORE_TOOLS:
        raise ValueError(f"the {key.split('.')[1]} tool cannot be turned off (approvals go through it)")
    if k.kind == "enum":
        if value not in k.choices:
            raise ValueError(f"{key} must be one of {', '.join(k.choices)}")
        return value
    if k.kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if k.kind == "int":
        if not isinstance(value, int) or isinstance(value, bool) or not k.bounds[0] <= value <= k.bounds[1]:
            raise ValueError(f"{key} must be a whole number from {k.bounds[0]} to {k.bounds[1]}")
        return value
    if k.kind == "time":
        if not isinstance(value, str) or not re.fullmatch(_HHMM, value):
            raise ValueError(f"{key} must be HH:MM")
        return value
    if k.kind == "time_range":
        if not isinstance(value, str) or not re.fullmatch(_HHMM + "-" + _HHMM, value):
            raise ValueError(f"{key} must be HH:MM-HH:MM")
        return value
    if k.kind == "weekday_time":
        if not isinstance(value, str) or not _WEEKDAY_TIME.fullmatch(value):
            raise ValueError(f"{key} must be like 'Sun 17:00'")
        return value
    if k.kind == "tz":
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(str(value))
        except Exception as e:  # noqa: BLE001 - any bad zone name
            raise ValueError(f"{key} must be an IANA time zone") from e
        return value
    if k.kind == "list":
        if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value) or len(value) > 50:
            raise ValueError(f"{key} must be a list of names")
        return value
    if k.kind == "latlon":  # task 0099: weather.home {"lat", "lon", "label"}
        ok = isinstance(value, dict) and set(value) <= {"lat", "lon", "label"}
        lat, lon, label = (value.get("lat"), value.get("lon"), value.get("label", "")) if ok else (0, 0, "")
        num = (int, float)
        if not (
            ok
            and isinstance(lat, num)
            and not isinstance(lat, bool)
            and isinstance(lon, num)
            and not isinstance(lon, bool)
            and -90 <= lat <= 90
            and -180 <= lon <= 180
            and isinstance(label, str)
            and len(label) <= 100
            and "\n" not in label
        ):
            raise ValueError(f"{key} must be {{lat, lon, label}} with a latitude and a longitude")
        return {"lat": float(lat), "lon": float(lon), "label": label.strip()}
    if k.kind == "emoji":
        if not isinstance(value, str) or not 1 <= len(value) <= 8 or value.isascii():
            raise ValueError(f"{key} must be one emoji")
        return value
    # text
    lo, hi = k.bounds or (1, 300)
    if not isinstance(value, str) or "\n" in value or not lo <= len(value.strip()) <= hi:
        raise ValueError(f"{key} must be one line of {lo}-{hi} characters")
    return value.strip()
