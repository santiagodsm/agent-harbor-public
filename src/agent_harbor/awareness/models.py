"""The model policy (the design notes; task 0077 P1, the M0 part bd05be9 left out).

One resolver for every model step: `model_for(role, settings, env)`.

Order: the `models.<role>` setting (his tap, design 7.1), then the job's own config (`job=`), then
the step's environment variable (kept for deploys), then the role's default (8A.2). Allowed values
are only `sonnet` and `opus` (the owner's decision 2026-10-28: no Haiku anywhere; the local route
of 8B is not part of this resolver tonight). Anything else, Haiku and `local` included, is refused
with a WARNING log line (prefix "incident: model policy") and the role's DEFAULT is used, not the
next source in the order.

Two layers: the coordinator resolves the model into the lease (`lease_model`, inside the lease
transaction), and the worker checks the lease's model against the same allowlist before it starts
Claude (`check_lease_model`).

Light on purpose (standard library only at import): the worker, harbor-files and the engine MCP
server import it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass

log = logging.getLogger("agent_harbor.awareness.models")

ALLOWED = ("sonnet", "opus")
REFUSED_MARK = "incident: model policy"


@dataclass(frozen=True)
class Role:
    default: str
    env: tuple[str, ...]  # environment variables, first non-empty wins
    step: str


def _env(role: str, *legacy: str) -> tuple[str, ...]:
    return ("HARBOR_MODEL_" + role.upper(), *legacy)


# Design 8A.2, the non-work roles (handoff 2026-10-28 section 10). `review` stays fixed Opus
# (CLAUDE.md Rule 3) and is not a setting; the work_* roles (local model) are not built tonight.
ROLES: dict[str, Role] = {
    "triage_mail": Role("sonnet", _env("triage_mail", "HARBOR_ENGINE_TRIAGE_MODEL"), "mail triage"),
    "triage_web": Role("sonnet", _env("triage_web", "HARBOR_ENGINE_TRIAGE_MODEL"), "web page triage"),
    "file_enrich": Role("sonnet", _env("file_enrich"), "file and audio enrichment"),
    "morning_brief": Role("sonnet", _env("morning_brief"), "today summary (6.3)"),
    "week_brief": Role("sonnet", _env("week_brief"), "week summary (6.3)"),
    "tracker_classify": Role("sonnet", _env("tracker_classify"), "tracker first pass (5.3)"),
    "tracker_note": Role("sonnet", _env("tracker_note"), "tracker living note (5.3)"),
    "tracker_resolve": Role("opus", _env("tracker_resolve"), "second pass on unsure tracker entries"),
    "data_map": Role("opus", _env("data_map"), "map of lists and calendars (5A)"),
    "calendar_classify": Role("sonnet", _env("calendar_classify"), "calendar classes and periods (6.7)"),
    "learn": Role("opus", _env("learn"), "memory extraction after conversations (2.3 b)"),
    "consolidate": Role("opus", _env("consolidate"), "nightly consolidation and review proposals"),
    "profile_learn": Role("opus", _env("profile_learn"), "weekly writing-profile learning"),
    "chat": Role("opus", _env("chat", "HARBOR_CLAUDE_MODEL"), "chat and act sessions"),
    "memory_backfill": Role("sonnet", _env("memory_backfill"), "memory backfill candidates (A1, 2.3 e)"),
    # task 0099 (N0, the 2026-10-29 night): Sonnet by default, Opus allowed, Haiku and local refused
    "replan_diagnose": Role("sonnet", _env("replan_diagnose"), "failure diagnosis (F1/F2, item 1.2)"),
    "job_repair": Role("sonnet", _env("job_repair"), "job self-repair diagnosis (F3, item 1.7)"),
    "triage_text": Role("sonnet", _env("triage_text"), "text message triage (M2)"),
    "school_extract": Role("sonnet", _env("school_extract"), "school newsletter extraction (S1)"),
    "school_brief": Role("sonnet", _env("school_brief"), "per-child school brief (S1)"),
    "travel_extract": Role("sonnet", _env("travel_extract"), "trips and reservations from mail (S2)"),
    "subscription_extract": Role("sonnet", _env("subscription_extract"), "subscriptions from receipts (S3)"),
    # task 0135 (WP6, chat design 5.2): the chat lane's direct API fast path. Same allowlist (Sonnet,
    # Opus); the names map to API model ids below, never to Haiku or Fable.
    "chat_fast": Role("sonnet", _env("chat_fast"), "chat fast path (direct API, ordinary turns)"),
    "chat_hard": Role("opus", _env("chat_hard"), "chat fast path (direct API, hard turns)"),
}

# Task 0135 (WP6): the API model id of each allowed name (the fast path calls the Claude API
# directly, so it needs full ids, not Claude Code's aliases). Refusal fallbacks
# (server-side-fallback-2026-07-01, array form) only to an older model of the SAME family; the
# ledger records the model that actually answered.
API_MODEL_IDS = {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
API_FALLBACK_IDS = {"claude-sonnet-5-5": "claude-sonnet-5", "claude-opus-5-5": "claude-opus-4-8"}
# Effort per fast-path role (design 5.2): Sonnet low for chat, Opus medium for hard turns.
API_EFFORT = {"chat_fast": "low", "chat_hard": "medium"}


def api_model_id(model, role: str) -> str:
    """The API model id for a fast-path call: the name checked against the allowlist first
    (anything else, Haiku and Fable included, is refused and logged: the role's default is used),
    then mapped. A full id is accepted only when it is one of the two mapped ids."""
    v = _norm(model)
    if v in API_MODEL_IDS.values():
        return v
    return API_MODEL_IDS[check_lease_model(model, role)]


def setting_key(role: str) -> str:
    return f"models.{role}"


def _norm(value) -> str | None:
    """A configured value as a model name, or None when nothing is configured. JSON-quoted
    strings (settings store JSON) are unquoted; anything non-text is a refused value."""
    if value is None:
        return None
    if not isinstance(value, str):
        return "<" + type(value).__name__ + ">"
    v = value.strip().strip('"').strip().lower()
    return v or None


def _refuse(role: str, value: str, source: str, default: str) -> str:
    log.warning("%s: %r for role %s (from %s) refused; using %s", REFUSED_MARK, value, role, source, default)
    return default


def model_for(
    role: str,
    settings: Mapping | None = None,
    env: Mapping[str, str] | None = None,
    *,
    job: Mapping | None = None,
) -> str:
    """The model for one step. `settings`: the explicitly set settings ({"models.<role>": value};
    pass only rows that exist, not registry defaults). `env`: an environment mapping (os.environ
    when None). `job`: the job's config, its "model" key. Raises KeyError for an unknown role."""
    r = ROLES[role]
    env = os.environ if env is None else env
    sources: list[tuple[str, object]] = [
        ("setting " + setting_key(role), (settings or {}).get(setting_key(role)))
    ]
    sources.append(("job config", (job or {}).get("model") if isinstance(job, Mapping) else None))
    for name in r.env:
        sources.append(("env " + name, env.get(name)))
    for source, raw in sources:
        v = _norm(raw)
        if v is None:
            continue
        if v in ALLOWED:
            return v
        return _refuse(role, v, source, r.default)
    return r.default


def check_lease_model(model, role: str) -> str:
    """Worker side, the second layer: the model the lease carries, checked against the same
    allowlist before Claude starts. Missing -> the role's default; refused -> default + log."""
    r = ROLES[role]
    v = _norm(model)
    if v is None:
        return r.default
    if v in ALLOWED:
        return v
    return _refuse(role, v, "lease/worker config", r.default)


def reported(model) -> str | None:
    """A model name a worker reported, for engine_usage.model: an allowed name, else None."""
    v = _norm(model)
    return v if v in ALLOWED else None


def lease_model(c, role: str, person: str | None, scope: str, *, job: Mapping | None = None, env=None) -> str:
    """Coordinator side, inside the lease transaction (`c` a sqlite3 connection or the Database):
    the explicit `models.<role>` setting of this person and scope, then model_for. Never raises
    on a database problem (an older schema has no setting table: no setting)."""
    explicit: dict = {}
    if person:
        from agent_harbor.awareness import settings as S

        v = S.explicit(c, person, scope, setting_key(role))
        if v is not None:
            explicit[setting_key(role)] = v
    return model_for(role, explicit, env, job=job)
