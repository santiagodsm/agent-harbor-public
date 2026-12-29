""""Try again" after a failed chat turn (task 0131, CHAT_EXPERIENCE_DESIGN 3.7).

Coordinator side, plain code. Called from Coordinator.submit_chat for a message in a chat topic
(switch `chat_prompt_v2`, missing = on):

    on_message(co, conv, text) -> Outcome
        Not a try-again phrase: Outcome(handled=False, preamble=None) (normal chat).
        A try-again phrase ("try again", "again", "retry", "otra vez", "reintenta", "de nuevo",
        "inténtalo de nuevo", ...) and the newest chat turn in this conversation has a failure
        record of class `missing_capability` (or one whose diagnosis said so) while the `replan`
        switch is on:
          - record still open: start the existing replan path (replan.missing_capability with the
            diagnosis spec, else replan.start_diagnosis, which builds the tool and reruns) and
            say "I'll build what's missing and retry; I'll tell you here." No new chat turn.
          - replan already working on it (diagnosing, parked on the build, retrying, rerun):
            say so once. No new chat turn.
        Any other try-again: a normal chat turn whose prompt carries TRY_AGAIN_NOTE, so the session
        checks its current tools instead of repeating an earlier refusal ("phase 1, read-only",
        Oct 28 messages 100-109).

Never raises: on any error the message is a normal chat turn (logged).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

log = logging.getLogger("agent_harbor.chat_retry")

SWITCH = "chat_prompt_v2"
TRY_AGAIN_RE = re.compile(
    r"^\s*(?:(?:please|pls|por ?favor|porfa)[\s,]+)?"
    r"(?:try (?:it )?again|again|retry|one more time|"
    r"otra vez|reintenta(?:lo)?|de nuevo|int[eé]nta(?:lo)? (?:de nuevo|otra vez)|"
    r"vuelve a intentar(?:lo)?|intenta (?:de nuevo|otra vez))"
    r"(?:[\s,]+(?:please|pls|por ?favor|porfa))?\s*[.!¡?¿]*\s*$",
    re.IGNORECASE,
)
TRY_AGAIN_NOTE = (
    "[Agent Harbor note: he is asking you to try his last request again. Your tools are exactly the "
    "ones listed now; an earlier refusal in this chat may be out of date, so do not repeat it. If a "
    "tool is really missing, build it with harbor-tools, then do the job.]"
)
WORKING = ("retrying", "diagnosing", "parked", "rerun")
LINES = {
    "start": (
        "I'll build what's missing and retry; I'll tell you here.",
        "Voy a construir lo que falta y lo intento otra vez; te aviso aquí.",
    ),
    "working": (
        "Already on it: I'm building what's missing and will retry; I'll tell you here.",
        "Ya estoy en eso: estoy construyendo lo que falta y lo intento otra vez; te aviso aquí.",
    ),
}


@dataclass(frozen=True)
class Outcome:
    handled: bool = False  # True: answered here, no chat task
    preamble: str | None = None  # for the normal chat turn


def is_try_again(text: str | None) -> bool:
    return bool(TRY_AGAIN_RE.match(str(text or "")))


def _on(key: str) -> bool:
    try:
        from agent_harbor.awareness import switches

        return bool(switches.enabled(key))
    except Exception:  # noqa: BLE001 - missing = on
        return True


def _latest_failure(db, conversation_id: int):
    """The failure record of the newest chat turn in this conversation, or None."""
    t = db.one(
        "SELECT task_id FROM task WHERE conversation_id=? AND kind='chat' ORDER BY task_id DESC LIMIT 1",
        (int(conversation_id),),
    )
    if t is None:
        return None
    return db.one(
        "SELECT * FROM run_failure WHERE task_id=? OR original_task_id=? ORDER BY failure_id DESC LIMIT 1",
        (int(t["task_id"]), int(t["task_id"])),
    )


def _diagnosis(rec) -> dict:
    try:
        d = json.loads(rec["diagnosis"] or "{}")
    except (TypeError, ValueError, KeyError, IndexError):
        return {}
    return d if isinstance(d, dict) else {}


def _missing_capability(rec) -> bool:
    mc = "missing_capability"
    return rec["cause_class"] == mc or _diagnosis(rec).get("decision") == mc


def on_message(co, conv, text: str) -> Outcome:
    try:
        if not is_try_again(text) or not _on(SWITCH):
            return Outcome()
        from agent_harbor import failures

        lang = failures.guess_lang(text)
        rec = _latest_failure(co.db, conv["conversation_id"])
        if rec is None or not _missing_capability(rec) or not _on("replan"):
            return Outcome(preamble=TRY_AGAIN_NOTE)
        if rec["status"] in WORKING or rec["build_task_id"] is not None and rec["status"] != "open":
            _say(co, conv, LINES["working"], lang)
            return Outcome(handled=True)
        if rec["status"] != "open":  # solved, dropped or given up: a fresh turn, told to recheck
            return Outcome(preamble=TRY_AGAIN_NOTE)
        from agent_harbor import replan

        spec = _diagnosis(rec).get("spec")
        if isinstance(spec, dict) and spec.get("name"):
            step = replan.missing_capability(co, rec, spec)
        else:
            step = replan.start_diagnosis(co, rec, same_error=False)
        if step != "tell":  # "tell": replan already said why it stops (with the record)
            _say(co, conv, LINES["start"], lang)
        co.db.audit("coordinator", "chat.try_again", step, entity=f"failure:{rec['failure_id']}")
        return Outcome(handled=True)
    except Exception:  # noqa: BLE001 - never block his message: a normal chat turn instead
        log.exception("try again: handled as a normal chat turn")
        return Outcome()


def _say(co, conv, lines: tuple[str, str], lang: str) -> None:
    from agent_harbor import agents as registry
    from agent_harbor.coordinator.service import says

    agent = conv["preferred_agent"] or registry.default_agent()
    co.reply(
        conv["chat_id"],
        conv["message_thread_id"] or None,
        says(agent, lines[1] if lang == "es" else lines[0]),
        conv["conversation_id"],
        None,
        agent,
    )
