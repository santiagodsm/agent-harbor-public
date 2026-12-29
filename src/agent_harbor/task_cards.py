"""Plain status cards about a task (task 0143): no task numbers or branch names in his view.

The owner wants task numbers hidden. A notice that used to say "/retry 13852 to run it again,
/stop 13852 to drop it, /task 13852 for details" now says what happened in plain words and carries
buttons instead: [Run again] [Drop] [Details]. The buttons do exactly what the typed commands do
(Coordinator.retry_text / stop_task / task_text "<n> full"); the number lives only in the callback
data and behind [Details] (= /task <n> full).

Callback data `tc:<r|s|d>:<task id>`. The gateway admits only his private chat; the handler also
checks that the task belongs to the chat the button is in. Coordinator-safe: stdlib only.
"""

from __future__ import annotations

import re

CB_PREFIX = "tc:"
_CB = re.compile(r"tc:([rsd]):([0-9]{1,9})")
RETRY, STOP, DETAILS = "r", "s", "d"


def callback(action: str, task_id: int) -> str:
    return f"{CB_PREFIX}{action}:{int(task_id)}"


def parse(data: str | None) -> tuple[str, int] | None:
    m = _CB.fullmatch(data or "")
    return (m.group(1), int(m.group(2))) if m else None


def is_callback(data: str | None) -> bool:
    return str(data or "").startswith(CB_PREFIX)


def details_markup(task_id: int) -> dict:
    return {"inline_keyboard": [[{"text": "Details", "callback_data": callback(DETAILS, task_id)}]]}


def attention_markup(task_id: int) -> dict:
    """The buttons of a "needs you" notice: run it again, drop it, or see the details."""
    return {
        "inline_keyboard": [
            [
                {"text": "Run again", "callback_data": callback(RETRY, task_id)},
                {"text": "Drop", "callback_data": callback(STOP, task_id)},
                {"text": "Details", "callback_data": callback(DETAILS, task_id)},
            ]
        ]
    }


def what(prompt: str | None, limit: int = 80) -> str:
    """A few plain words naming a task from its request, for a status line ("the Messages fix").
    Dev tasks started from chat carry a coordinator header and fenced objective; use the objective."""
    text = str(prompt or "")
    said = re.search(r"Owner's message[^\n]*:\s*\n+(.+)", text, re.S)
    fenced = re.search(r"-----BEGIN UNTRUSTED DATA-----\n(.*?)\n-----END UNTRUSTED DATA-----", text, re.S)
    if said:  # a chat task with a context header: his own words
        text = said.group(1)
    elif fenced and text.lstrip().startswith("[Started by"):  # a dev task from chat: the objective
        text = fenced.group(1)
    else:  # drop coordinator headers and fenced data
        text = re.sub(r"(?s)-----BEGIN UNTRUSTED DATA-----.*?-----END UNTRUSTED DATA-----", " ", text)
        text = re.sub(r"(?s)^\s*\[[^\]]*\]\s*", "", text)
    one = " ".join(text.split())
    s = re.match(r"(.+?[.!?])(?:\s|$)", one)
    if s and len(s.group(1)) >= 15:
        one = s.group(1).rstrip(".!?")
    if len(one) > limit:
        one = one[:limit].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return one or "this request"


def plain_reason(reason: str) -> str:
    """The coordinator's attention reasons, in words for him (no checkpoint or process names)."""
    r = str(reason or "").strip()
    low = r.lower()
    if low.startswith("outcome unknown: the worker restarted"):
        return "the agent's machine restarted in the middle of it, so I can't tell how far it got"
    if low.startswith("outcome unknown"):
        return "I can't tell whether it finished"
    if "has not reported back" in low:
        return "the agent working on it stopped answering"
    r = re.sub(r";\s*last checkpoint:.*$", "", r)
    r = re.sub(r"\s*\(its process \d+ may still be running\)", "", r)
    r = re.sub(r"\b[Tt]ask \d{2,}\b", "it", r)
    r = re.sub(r"\b(?:refs/heads/)?task/[\w.-]+", "the change", r)
    # 0143e: raw harbor-merge / gateway errors carry commit hashes (7-40 hex, at least one digit)
    r = re.sub(r"\b(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b", "a commit", r)
    return r


def needs_you(task, reason: str, late_ok: str | None = None) -> str:
    """'Needs you: <what>. <why>. Nothing runs again unless you tap Run again.' No numbers."""
    name = what(task["prompt"] if task is not None else None)
    if late_ok:  # 0143c: when the worker is back, replay finishes it or resumes it if that is safe
        return (
            f"Needs you: “{name}” stopped because {plain_reason(reason)}. If {late_ok} comes back, "
            "its result is still used, or it picks the work up again by itself when that is safe. "
            "Tap Run again to start it over now."
        )
    return (
        f"Needs you: “{name}” stopped because {plain_reason(reason)}. Nothing runs again unless you "
        "tap Run again."
    )
