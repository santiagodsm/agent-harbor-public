"""Voice-note replies with macOS `say` (task 0137, WP8; CHAT_EXPERIENCE_DESIGN 6.3).

When the owner SENT a voice note and the agent's answer is short (under REPLY_MAX_CHARS), the
answer also goes back as a Telegram voice note. The text reply is always sent too (first); the
voice note is an extra, best effort, and never retried in a loop.

Flow:
1. files_topic._run_todo hands the transcript to the agent and then calls `mark_voice_turn`: the
   inbound message row gets `attachment_json = {"kind": "voice_note"}` (migration 0052 column).
2. When the chat task completes, the coordinator calls `maybe_enqueue` right after it queues the
   text reply. If the task's own inbound message is a voice note, the reply is short and the switch
   `voice_replies` is on, one outbox row of kind `voice` is queued. Its text is the plain speech
   text; conversation_id stays NULL so `outbound_sent` does not copy it into the history (the text
   reply is already there).
3. The gateway outbox hands a `voice` row to `deliver` (one line in `_deliver`, through
   FilesDesk.voice_out). It detects the language (es/en) and asks transcribe-svc
   (`POST /v1/speak` on 127.0.0.1:8746, its token file) for the OGG/Opus bytes: `say -v Paulina`
   (Spanish, Mexico) or `say -v Samantha` (English) -> AIFF -> ffmpeg -> OGG/Opus 48 kHz mono
   (transcribe/speak.py). Then `sendVoice` in the same topic.

Why transcribe-svc and not here: CLAUDE.md Rule 1, the coordinator process never starts a process
(tests/test_phase1_rule1.py); transcribe-svc already runs ffmpeg with timeouts on the internal disk.
Resources: two short child processes there (about 1 s, a few MB); nothing stays loaded; no TCC
(`say -o` writes a file). Failure (service down, no `say`, timeout, Telegram refusal) marks the row
failed with a reason, once; the text reply was already delivered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

import httpx
from telegram.error import BadRequest, Forbidden

from agent_harbor.transcribe.settings import DEFAULT_TRANSCRIBE_PORT

log = logging.getLogger("agent_harbor.gateway.voice_reply")

KIND = "voice"  # outbound_message.kind
ATTACHMENT_KIND = "voice_note"  # message.attachment_json kind of an inbound voice note
SWITCH = "voice_replies"
REPLY_MAX_CHARS = 700  # design 6.3: longer answers stay text only
SPEAK_TIMEOUT_S = 45.0  # transcribe-svc: say + ffmpeg, about 1 s; hard caps of 30 s each there
SEND_TIMEOUT_S = 60.0

# ---- marking the inbound voice note --------------------------------------------------------------


def mark_voice_turn(db, chat_id: int, telegram_message_id: int | None) -> bool:
    """The transcript of a voice note was handed to the agent: tag its inbound message row so the
    reply knows to answer by voice too. Only rows with no attachment yet (never overwrites a photo
    attachment). True when a row was tagged."""
    if telegram_message_id is None:
        return False
    with db.tx() as c:
        cur = c.execute(
            "UPDATE message SET attachment_json=? WHERE direction='in' AND telegram_message_id=?"
            " AND attachment_json IS NULL AND conversation_id IN"
            " (SELECT conversation_id FROM conversation WHERE chat_id=?)",
            (json.dumps({"kind": ATTACHMENT_KIND}), int(telegram_message_id), int(chat_id)),
        )
        return cur.rowcount > 0


def _is_voice_turn(db, task_id: int) -> bool:
    row = db.one(
        "SELECT attachment_json FROM message WHERE task_id=? AND direction='in' ORDER BY message_id LIMIT 1",
        (int(task_id),),
    )
    if row is None or not row["attachment_json"]:
        return False
    try:
        return (json.loads(row["attachment_json"]) or {}).get("kind") == ATTACHMENT_KIND
    except (ValueError, AttributeError):
        return False


# ---- text -> speech text --------------------------------------------------------------------------

_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]+)\)")
_URL = re.compile(r"https?://\S+")
_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_MARKS = re.compile(r"[*_`#>|~]+")
_TAGS = re.compile(r"<[^<>]{1,40}>")
# emoji and pictographs: not spoken (say reads their names aloud)
_EMOJI = re.compile(
    "[\U0001f000-\U0001faff\U00002600-\U000027bf\U0001f900-\U0001f9ff\U00002190-\U000021ff"
    "\U00002b00-\U00002bff️‍]"
)
_SPACES = re.compile(r"[ \t]+")


def speech_text(text: str) -> str:
    """The reply as something to read aloud: no markdown, no code, no emoji, no raw URLs."""
    t = _CODE_BLOCK.sub(" ", text or "")
    t = _LINK.sub(r"\1", t)
    t = _URL.sub(" ", t)
    t = _TAGS.sub(" ", t)
    t = _MARKS.sub(" ", t)
    t = _EMOJI.sub("", t)
    t = re.sub(r"^\s*[-•]\s+", "", t, flags=re.M)  # list bullets
    lines = [_SPACES.sub(" ", ln).strip() for ln in t.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


_ES_WORDS = frozenset(
    "el la los las un una de del que y en es por para con no se lo le su al como pero más mas "
    "sí si ya está esta este esto hay muy también tu tus te mi me nos hoy mañana tienes tengo "
    "puedo puedes cuando dónde donde qué cómo listo hecho".split()
)
_EN_WORDS = frozenset(
    "the a an of and to in is it for on with that this you your are was be at as not have "
    "has i we will can do done what when where how today tomorrow there here ok".split()
)


def detect_lang(text: str) -> str:
    """'es' or 'en' by a small word count; Spanish punctuation or accents tip it to Spanish.
    Ties go to Spanish ."""
    t = (text or "").lower()
    words = re.findall(r"[a-záéíóúñü]+", t)
    es = sum(1 for w in words if w in _ES_WORDS)
    en = sum(1 for w in words if w in _EN_WORDS)
    if re.search(r"[¿¡ñáéíóú]", t):
        es += 2
    return "en" if en > es else "es"


# ---- enqueue (coordinator, inside the completion path) --------------------------------------------


def _switch_on() -> bool:
    try:
        from agent_harbor.awareness import switches

        return switches.enabled(SWITCH)
    except Exception:  # noqa: BLE001 - a broken switch file must not break the reply path
        return True  # same as switches: a missing key means on


def maybe_enqueue(service, task_id: int | None, body: str, chat_id: int, thread_id: int | None) -> int | None:
    """Called right after the text reply of a finished chat task is queued. Queues one `voice` row
    when the task came from a voice note, the reply is short and the switch is on. Never raises:
    the voice note is an extra and must not break the text reply."""
    try:
        if task_id is None or not _switch_on():
            return None
        raw = (body or "").strip()
        if not raw or len(raw) >= REPLY_MAX_CHARS:
            return None
        if not _is_voice_turn(service.db, task_id):
            return None
        spoken = speech_text(raw)
        if not spoken:
            return None
        # conversation_id NULL: the text reply already went into the history
        return service.db.enqueue_outbound(chat_id, thread_id, spoken, None, task_id, KIND)
    except Exception:  # noqa: BLE001
        log.exception("voice reply for task %s not queued", task_id)
        return None


# ---- synthesis (transcribe-svc) -------------------------------------------------------------------


class VoiceError(RuntimeError):
    pass


async def fetch_speech(home: Path, text: str, lang: str) -> bytes:
    """POST /v1/speak on transcribe-svc (127.0.0.1:8746, its token file). Raises VoiceError."""
    tok = await asyncio.to_thread(_read_token, Path(home) / "config" / "transcribe.token")
    if not tok:
        raise VoiceError("transcribe-svc token missing")
    try:
        async with httpx.AsyncClient(timeout=SPEAK_TIMEOUT_S) as c:
            r = await c.post(
                f"http://127.0.0.1:{DEFAULT_TRANSCRIBE_PORT}/v1/speak",
                json={"text": text, "lang": lang},
                headers={"Authorization": f"Bearer {tok}"},
            )
    except httpx.HTTPError as e:
        raise VoiceError(f"transcribe-svc not reachable ({type(e).__name__})") from e
    if r.status_code != 200 or not r.content:
        raise VoiceError(f"transcribe-svc speak {r.status_code}: {r.text[:200]}")
    return r.content


def _read_token(p: Path) -> str | None:
    try:
        return p.read_text().strip() or None
    except OSError:
        return None


# ---- delivery (gateway outbox) ---------------------------------------------------------------------


async def deliver(gw, row, claim: str) -> bool:
    """Send one `voice` outbox row. Failures are final (the text reply already went out); only a
    network error or a 429 from Telegram propagates so the outbox keeps its normal retry."""
    db = gw.service.db
    rid = int(row["id"])
    if not _switch_on():
        db.outbound_failed(rid, "voice_replies switched off", final=True, claim=claim)
        return False
    text = row["text"] or ""
    lang = detect_lang(text)
    try:
        data = await fetch_speech(gw.service.cfg.home, text, lang)
    except VoiceError as e:
        log.warning("voice reply %s: %s", rid, e)
        db.outbound_failed(rid, f"voice: {e}", final=True, claim=claim)
        return False
    thread = row["message_thread_id"]
    moved = gw.topics.moved_to(row["chat_id"], thread) if thread is not None else None
    if moved is not None:
        thread = moved
    try:
        msg = await gw.bot.send_voice(
            chat_id=row["chat_id"],
            voice=data,
            message_thread_id=thread,
            read_timeout=SEND_TIMEOUT_S,
            write_timeout=SEND_TIMEOUT_S,
        )
    except (BadRequest, Forbidden) as e:
        log.warning("voice reply %s refused by Telegram: %s", rid, e)
        db.outbound_failed(rid, f"voice: {e}", final=True, claim=claim)
        return False
    db.audit(
        "coordinator",
        "voice_reply.send",
        "ok",
        entity=f"outbound:{rid}",
        metadata={"lang": lang, "chars": len(text), "bytes": len(data)},
    )
    return db.outbound_sent(rid, msg.message_id, claim=claim)
