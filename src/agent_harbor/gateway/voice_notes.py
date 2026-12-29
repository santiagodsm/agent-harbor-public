"""Voice notes and audio cards on Telegram (W17; FP decision 10, sections 6.2 and 9).

A Telegram voice note is an *instruction*, not an archive upload:
1. the files desk downloads it to the internal disk and hands it to harbor-files with intent
   `instruction` (the coordinator never transcribes anything: CLAUDE.md Rule 1);
2. harbor-files transcribes it with transcribe-svc (local, on the mini) and sends a `transcript`
   event back;
3. the desk shows the transcript on the voice note's card and then hands the text to the topic's
   agent exactly as if the owner had typed it (same gateway path as a text message: Ask answers,
   Matters/Selfheal topics, project topics, plain chat). A transcript never becomes a /command.

Safety: an instruction is acted on at most once (the card is marked before the hand-off), and
only while it is fresh: a transcript that comes back more than STALE_INSTRUCTION_S after the voice
note (transcriber down for a while) is shown with [Send it] [Ignore] instead of being acted on.
A forwarded voice note (`forward_origin` or a legacy forward field) is never acted on by itself
either: its transcript gets the same [Send it] [Ignore] (review fix wave B, finding 3).
transcribe-svc down or not ready: the card says so and harbor-files retries by itself.

This module is pure rendering and small helpers; FilesDesk (files_topic.py) owns the I/O.
"""

from __future__ import annotations

import time
from collections.abc import Mapping

from telegram import Update

from agent_harbor.agents import pilot_says

STALE_INSTRUCTION_S = 30 * 60
CARD_TEXT_MAX = 3000  # characters of transcript shown on the card (Telegram limit is 4096)
VOICE_OPS = frozenset({"t", "m", "v", "g"})  # transcribe, catalog only, send it, ignore
_MARKUP_CHARS = "*`[]<>_"


def _btn(text: str, data: str) -> dict:
    return {"text": text[:60], "callback_data": data[:64]}


def _kb(rows: list[list[dict]]) -> dict | None:
    rows = [r for r in rows if r]
    return {"inline_keyboard": rows} if rows else None


def plain(text: str) -> str:
    """Transcript text as shown in a card: nothing our markdown renderer would act on."""
    return "".join(" " if ch in _MARKUP_CHARS else ch for ch in (text or ""))


def fmt_duration(seconds) -> str:
    try:
        s = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if s < 0:
        return ""
    h, rest = divmod(s, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _seconds(d) -> float | None:
    """PTB gives an int today and a timedelta in a later major version."""
    if hasattr(d, "total_seconds"):
        return float(d.total_seconds())
    return float(d) if isinstance(d, (int, float)) and not isinstance(d, bool) else None


# review fix wave B (finding 3): a forwarded voice note is someone else's voice (or an old one of
# The owner's), not an instruction he is giving now. `forward_origin` is the Bot API 7.0 field;
# the others are the pre-7.0 fields, still checked in case an older payload or library sets them.
_FORWARD_FIELDS = (
    "forward_origin",
    "forward_from",
    "forward_from_chat",
    "forward_sender_name",
    "forward_date",
    "forward_from_message_id",
    "forward_signature",
)


def is_forwarded(m) -> bool:
    """True when the message was forwarded (any Bot API version). Fail closed on odd objects."""
    if m is None:
        return False
    for name in _FORWARD_FIELDS:
        try:
            if getattr(m, name, None):
                return True
        except Exception:  # noqa: BLE001 - a removed/deprecated attribute must not break intake
            continue
    extra = getattr(m, "api_kwargs", None)  # fields this library version does not model
    if isinstance(extra, Mapping) and any(extra.get(k) for k in _FORWARD_FIELDS):
        return True
    return False


def voice_of(m) -> dict | None:
    """What to download for a voice note, or None."""
    if m is None or getattr(m, "voice", None) is None:
        return None
    v = m.voice
    when = m.date.strftime("%Y-%m-%d_%H%M%S") if getattr(m, "date", None) else "voice"
    return {
        "tg_file": v.file_id,
        "name": f"voice-{when}.oga",
        "size": v.file_size,
        "duration": _seconds(v.duration),
        "forwarded": is_forwarded(m),
    }


def message_stub(m) -> dict:
    """The parts of the voice message needed to replay its transcript as a text message later
    (no voice object, no caption). Stored in the card."""
    d = m.to_dict()
    out = {
        k: d[k]
        for k in ("message_id", "date", "chat", "from", "message_thread_id", "is_topic_message")
        if k in d
    }
    r = d.get("reply_to_message")
    if isinstance(r, dict):
        out["reply_to_message"] = {k: r[k] for k in ("message_id", "date", "chat", "from", "text") if k in r}
    return out


def instruction_text(text: str) -> str:
    """The transcript as the agent gets it. A leading '/' is dropped: speech never runs a command."""
    t = (text or "").strip()
    while t.startswith("/"):
        t = t[1:].lstrip()
    return t


def instruction_update(card: dict, text: str, bot) -> Update | None:
    """A text-message Update equal to the voice note but with the transcript as its text, so the
    gateway routes it exactly like a typed message (same update id: submit_chat stays idempotent)."""
    msg = card.get("msg")
    if not isinstance(msg, dict) or card.get("update_id") is None:
        return None
    body = instruction_text(text)
    if not body:
        return None
    return Update.de_json({"update_id": int(card["update_id"]), "message": {**msg, "text": body}}, bot)


def decide_dispatch(card: dict, now: float | None = None) -> str:
    """'send' (fresh), 'stale' (ask first), 'none' (nothing to send or no way to send it).
    A forwarded voice note is always asked first (review fix wave B, finding 3)."""
    if card.get("empty") or not (card.get("transcript") or "").strip() or not card.get("msg"):
        return "none"
    if card.get("forwarded"):
        return "stale"
    age = (now or time.time()) - float(card.get("created") or now or time.time())
    return "send" if age <= STALE_INSTRUCTION_S else "stale"


def render_audio(card: dict) -> tuple[str, dict | None] | None:
    """Text and buttons for a voice-note card, or an audio question/waiting state of any card.
    None: not an audio state, the regular file card renderer handles it."""
    kind = card.get("kind") or "received"
    fid = card.get("file_id")
    if kind == "audio_question" and fid:
        name = plain(card.get("name") or "This file")[:120]
        text = f"{name}: is it a song or speech? A song is only cataloged; speech is transcribed."
        return pilot_says(text), _kb(
            [[_btn("Transcribe", f"fp:t:{fid}"), _btn("Catalog only", f"fp:m:{fid}")]]
        )
    if not card.get("voice"):
        if kind == "audio_waiting":
            name = plain(card.get("name") or "file")[:120]
            text = (
                f"Saved {name}. The transcriber is not available right now;"
                " it will be transcribed when it is back."
            )
            return pilot_says(text), _kb([[_btn("Choose a folder", f"fp:c:{fid}")]] if fid else [])
        return None
    dur = fmt_duration(card.get("duration"))
    head = f"Voice note ({dur})" if dur else "Voice note"
    rows: list[list[dict]] = []
    if kind == "received":
        if card.get("service") == "down":
            text = f"{head} saved. The file service is not running; it will be transcribed later."
        else:
            text = f"{head}. Transcribing..."
    elif kind == "landed":
        text = f"{head}. Transcribing..."
    elif kind == "drive_not_responding":
        text = f"{head}. The storage drive is not responding; it will be transcribed when it is back."
    elif kind == "audio_waiting":
        text = f"{head}. The transcriber is not available right now; it will be transcribed when it is back."
    elif kind == "transcript":
        t = (card.get("transcript") or "").strip()
        if card.get("empty") or not t:
            text = f"{head}: nothing recognizable was said."
        else:
            shown = plain(t[:CARD_TEXT_MAX]).strip()
            more = len(t) > CARD_TEXT_MAX or card.get("cut")
            text = f'{head}: "{shown}{"..." if more else ""}"'
        if card.get("saved"):
            text += "\nAlso saving it in your library."
        state = card.get("dispatch")
        if state == "stale" and fid:
            if card.get("forwarded"):
                text += "\nThis voice note was forwarded. Send it to the agent as your instruction?"
            else:
                text += "\nIt was transcribed late. Send it to the agent now?"
            rows.append([_btn("Send it", f"fp:v:{fid}"), _btn("Ignore", f"fp:g:{fid}")])
        elif state == "ignored":
            text += "\nNot sent to the agent."
        elif state == "lost":
            text += "\nCould not hand it to the agent; send it again or type it."
    elif kind == "failed":
        text = (
            f"Could not transcribe the voice note: {plain(str(card.get('error') or 'unknown error'))[:200]}."
        )
    elif kind == "duplicate":
        text = f"{head}: the same recording was received before; not acted on again."
    else:
        return None  # "save this": proposal, filed... use the regular card
    if card.get("note"):
        text += f"\n{card['note']}"
    return pilot_says(text), _kb(rows)
