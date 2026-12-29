"""Chat lane router (task 0135 WP6, the design notes): no model, rules only.

Before a chat turn the lane decides: the direct API fast path, or the `claude -p` path (CLI). The
fast path is only for ordinary chat; anything that creates work, belongs to a project, carries a
document, resumes a parked CLI session or runs without a working budget guard goes to the CLI.
Everything else starts on the fast path, and the model itself hands off (tool `handoff_to_worker`).

Second decision: Sonnet 5.5 (`chat_fast`) or Opus 5.5 (`chat_hard`) for the first call, from his
words (asks for depth, rejects the last answer) and the size of the message.

Standard library only; pure functions (tests call them with plain dicts).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

FAST = "fast"
CLI = "cli"

# /commands that create work (design 5.2). Any other leading "/" text reaching a chat turn is plain chat.
WORK_COMMANDS = ("/dev", "/local", "/mini", "/macbook", "/all")
LONG_MESSAGE_CHARS = 1500  # design 5.2: longer than this starts on Opus

# Asks for depth (Spanish and English). Word-boundary matches, case and accents folded.
_DEPTH = re.compile(
    r"\b(piensa bien|piensalo bien|analiza|analizalo|a fondo|en detalle|profundiza|"
    r"think hard|think carefully|think it through|in depth|deep dive|full analysis)\b"
    r"|^\s*full\b|\bfull[.!]?\s*$"  # "full" as his depth word: alone at the start or the end
)
# He rejects the last answer.
_REJECT = re.compile(
    r"^\s*(no[,.!]?\s+(eso|esta|está|asi|así|that|it'?s|this)\b|"
    r"(eso|esto) (esta|está) mal|esta mal|está mal|incorrecto|equivocad[oa]|"
    r"that'?s (wrong|not right|incorrect)|wrong answer|you'?re wrong|not what i (asked|meant))"
)
_FOLD = str.maketrans("áéíóúüñÁÉÍÓÚÜÑ", "aeiouunAEIOUUN")
IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/heic")


@dataclass(frozen=True)
class Route:
    path: str  # FAST | CLI
    reason: str
    role: str = "chat_fast"  # chat_fast (Sonnet) | chat_hard (Opus); only for FAST


def _fold(text: str) -> str:
    return (text or "").translate(_FOLD).lower()


def attachments(task: dict) -> list[dict]:
    """The turn's attachments as [{kind, mime}] from the lease (WP8 puts them in `attachment` or
    `attachments`; the fast lease adds `fast.attachment`). Unknown shapes count as documents."""
    out: list[dict] = []
    fast = task.get("fast") if isinstance(task.get("fast"), dict) else {}
    for raw in (task.get("attachment"), task.get("attachments"), fast.get("attachment")):
        items = raw if isinstance(raw, list) else [raw] if raw else []
        for a in items:
            if isinstance(a, dict):
                out.append(a)
            else:
                out.append({"kind": "document"})
    return out


def is_photo(a: dict) -> bool:
    mime = str(a.get("mime") or a.get("mime_type") or "").lower()
    return a.get("kind") == "photo" or mime in IMAGE_TYPES


def budget_allows(task: dict) -> tuple[bool, str]:
    """The coordinator's budget guard verdict carried in the lease (`fast.budget`, WP7). Missing,
    malformed or not explicitly allowing: the fast path does not run (the guard
    fails closed)."""
    fast = task.get("fast")
    b = fast.get("budget") if isinstance(fast, dict) else None
    if not isinstance(b, dict):
        return False, "budget guard unavailable"
    if b.get("allowed") is not True:
        return False, str(b.get("reason") or "budget reached")[:100]
    return True, "ok"


def route(task: dict, *, switch_on: bool, key_present: bool, api_failures: int = 0) -> Route:
    """CLI or FAST for this turn (design 5.2 rules, in order)."""
    if not switch_on:
        return Route(CLI, "switch fast_path off")
    if task.get("kind", "chat") != "chat":
        return Route(CLI, "not a chat turn")
    if not key_present:
        return Route(CLI, "no API key")
    ok, why = budget_allows(task)
    if not ok:
        return Route(CLI, why)
    if api_failures >= 2:
        return Route(CLI, "API failed twice")
    if task.get("ask") or task.get("rollover") or task.get("ask_grant"):
        return Route(CLI, "resumes a CLI session")  # answered Ask / rollover: continue that session
    eng = task.get("engine")
    if isinstance(eng, dict) and (eng.get("act") is True or "mode" in eng):
        return Route(CLI, "engine step")
    if task.get("required_capability") or task.get("onboard"):
        return Route(CLI, "needs a capability")
    if task.get("workdir") or task.get("project") or task.get("project_dirs"):
        return Route(CLI, "project topic")
    fast = task.get("fast") if isinstance(task.get("fast"), dict) else {}
    if fast.get("project_topic"):
        return Route(CLI, "project topic")
    prompt = str(task.get("prompt") or "")
    head = prompt.lstrip().split(maxsplit=1)[0].lower() if prompt.strip() else ""
    if head.split("@", 1)[0] in WORK_COMMANDS:
        return Route(CLI, "work command")
    atts = attachments(task)
    if any(not is_photo(a) for a in atts):
        return Route(CLI, "document attached")
    return Route(FAST, "ordinary chat", role="chat_hard" if escalate(prompt, atts) else "chat_fast")


def escalate(prompt: str, atts: list[dict] | None = None) -> bool:
    """Opus 5.5 before the first call (design 5.2): he asks for depth, the message is long, an
    image comes with a question that needs reasoning, or he rejects the last answer."""
    text = _fold(prompt)
    if len(prompt or "") > LONG_MESSAGE_CHARS:
        return True
    if _DEPTH.search(text) or _REJECT.search(text):
        return True
    if atts and any(is_photo(a) for a in atts) and "?" in (prompt or "") and len(prompt or "") > 80:
        return True
    return False
