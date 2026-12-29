"""Task 0134 (WP5, chat experience design 4.3): the streaming feel in Telegram.

- 👀 at once on a message that goes to a model (setMessageReaction, fire-and-forget, 2 s timeout);
  removed when the reply goes out. Typing stays as the fallback when the reaction fails.
- Draft loop: per running chat turn (coordinator/stream_hub.py), `sendMessageDraft` with the text so
  far (Markdown -> HTML through tg_format, first 4,000 characters), at most one draft call per chat
  every DRAFT_MIN_INTERVAL_S (<= 2/s), refreshed every DRAFT_REFRESH_S (drafts expire after 30 s).
  Before any text: an empty draft (Telegram's "Thinking..." placeholder), then the tool status line.
  `can_stop` goes through api_kwargs (PTB 22.8 has no parameter); the stop arrives as the update
  field `stopped_message_generation` (read from the raw update, PTB does not know it).
- Edit fallback: when a draft call fails (anything but a 429), the chat switches to one placeholder
  message with a [Stop] button, edited at most once per EDIT_MIN_INTERVAL_S; the final outbox row
  replaces it (outbound_message.edit_message_id) instead of sending a new message.
- [Stop] message: drafts' own stop control is not visually confirmed in private-chat topics (WP0),
  so a run still going after STOP_BUTTON_AFTER_S gets a small "Working… [Stop]" message, deleted
  when the run ends.
- Stop: typed "stop"/"para"/"detente"/"cancela eso" alone in a topic with a running turn, the draft
  stop update or the [Stop] button -> Coordinator.stop_task (cancel + stream hub 409 -> the worker
  kills the process group). Reply: "Stopped." plus the text so far.
- Telegram 429 on drafts/edits: that turn stops streaming (the final reply still comes).

Everything here is behind the `stream_replies` switch (off: typing + one message, as before).
Never blocks the event loop on the network for long: every Bot call has a timeout; errors are logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, RetryAfter, TelegramError

from agent_harbor.agents import pilot_says
from agent_harbor.awareness import switches
from agent_harbor.gateway.tg_format import PARSE_MODE, html_to_plain, is_parse_error, render_chunks

log = logging.getLogger("agent_harbor.gateway.drafts")

SWITCH = "stream_replies"
SEEN_EMOJI = "👀"
REACTION_TIMEOUT_S = 2.0
CALL_TIMEOUT_S = 5.0
DRAFT_MIN_INTERVAL_S = 0.5  # design 4.3: <= 2 draft calls per second per chat
EDIT_MIN_INTERVAL_S = 1.0  # fallback: <= 1 edit per second per chat
DRAFT_REFRESH_S = 20.0  # drafts expire after 30 s (WP0): re-send well before that
STOP_BUTTON_AFTER_S = 8.0
DRAFT_STOP_CONFIRMED = False  # WP0: the native stop control in topics was not seen by a person
DRAFT_MAX_CHARS = 4000
LOOP_IDLE_S = 1.0
TERMINAL_CHECK_S = 3.0
STOP_PREFIX = "sx:"  # [Stop] button callback data: sx:<task id>
STOP_UPDATE_FIELD = "stopped_message_generation"
PARTIAL_MAX = 3000

_STOP_WORDS = frozenset(
    {
        "stop",
        "para",
        "parale",
        "detente",
        "detenlo",
        "cancela",
        "cancela eso",
        "cancelalo",
        "alto",
        "basta",
        "stop it",
        "cancel",
        "cancel that",
    }
)


def is_stop_words(text: str | None) -> bool:
    """'stop', 'para', 'detente', 'cancela eso' (and a few variants) ALONE, any case/accents/punctuation."""
    t = unicodedata.normalize("NFKD", (text or "").strip().lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r"[^\w\s]", " ", t)
    t = " ".join(t.split())
    return t in _STOP_WORDS


def render_draft(text: str, status: str | None) -> str:
    """What the draft shows: the answer so far, with the tool status line under it while a tool
    runs; only the status line before any text; '' (the thinking placeholder) before anything."""
    text = (text or "").strip()
    status = (status or "").strip()
    if text and status:
        return f"{text}\n\n_{status}_"
    return text or (f"_{status}_" if status else "")


def stop_markup(task_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Stop", callback_data=f"{STOP_PREFIX}{task_id}")]])


@dataclass
class Turn:
    task_id: int
    chat_id: int
    thread_id: int | None
    user_message_id: int | None = None
    reacted: bool = False
    started: float = 0.0
    sent_version: int = -1
    sent_at: float = float("-inf")
    sent_text: str | None = None
    placeholder_id: int | None = None  # edit fallback: the message being edited
    stop_msg_id: int | None = None  # the "Working… [Stop]" message (draft mode)
    disabled: bool = False  # 429 or a broken edit: no more streaming for this turn
    finished: bool = False
    checked_at: float = 0.0
    extra: dict = field(default_factory=dict)


class DraftStreamer:
    def __init__(self, gw):
        self.gw = gw
        self.bot = gw.bot
        self.turns: dict[int, Turn] = {}
        self._mode: dict[int, str] = {}  # chat id -> "draft" | "edit"
        self._chat_next: dict[int, float] = {}  # chat id -> earliest next draft/edit call
        self._bg: set[asyncio.Task] = set()

    @property
    def hub(self):
        return self.gw.service.stream_hub

    @staticmethod
    def enabled() -> bool:
        return switches.enabled(SWITCH)

    def mode(self, chat_id: int) -> str:
        return self._mode.get(chat_id, "draft")

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _spawn(self, coro, name: str) -> None:
        t = asyncio.create_task(coro, name=name)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    # ---- 👀 and turn registration ------------------------------------------------------------------

    async def seen(self, chat_id: int, message_id: int | None) -> None:
        """👀 on his message, at once and without waiting for Telegram (fire-and-forget)."""
        if message_id is None or not self.enabled():
            return
        self._spawn(self._react(chat_id, message_id, SEEN_EMOJI), f"react:{chat_id}:{message_id}")
        await asyncio.sleep(0)  # let the call start before the handler's database work

    async def _react(self, chat_id: int, message_id: int, emoji: str | None) -> bool:
        try:
            await asyncio.wait_for(
                self.bot.set_message_reaction(chat_id=chat_id, message_id=message_id, reaction=emoji or []),
                timeout=REACTION_TIMEOUT_S,
            )
            return True
        except Exception as e:  # noqa: BLE001 - cosmetic; typing is the fallback
            log.info(
                "reaction %s on message %s not set: %s", emoji or "(clear)", message_id, type(e).__name__
            )
            return False

    def track(self, task_id: int | None, chat_id: int, thread_id: int | None, message_id: int | None) -> None:
        """A chat turn was submitted for his message: remember where it lives (reaction removal,
        [Stop] message). The stream itself is found through the hub."""
        if task_id is None or not self.enabled():
            return
        t = self.turns.get(task_id)
        if t is None:
            self.turns[task_id] = Turn(
                task_id, chat_id, thread_id, message_id, reacted=message_id is not None, started=self._now()
            )

    # ---- the loop ----------------------------------------------------------------------------------

    async def loop(self, stop: asyncio.Event) -> None:
        """Wakes on every stream post (hub.changed) or at least every LOOP_IDLE_S."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(self.hub.changed.wait(), LOOP_IDLE_S)
            except TimeoutError:
                pass
            self.hub.changed.clear()
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - the loop never dies
                log.exception("draft loop tick failed")

    async def tick(self) -> int:
        """One pass: send what changed (throttled per chat), refresh old drafts, post [Stop]
        messages, finish turns that were stopped or ended. Returns the number of Bot calls made."""
        if not self.enabled():
            return 0
        calls = 0
        now = self._now()
        live: set[int] = set()
        for st in self.hub.active():
            live.add(st.task_id)
            turn = self.turns.get(st.task_id)
            if turn is None:
                turn = Turn(st.task_id, st.chat_id, st.thread_id, started=now)
                self.turns[st.task_id] = turn
            if turn.finished or turn.disabled:
                continue
            if self.hub.is_stopped(st.task_id):
                await self.finish(st.task_id, stopped=True)
                continue
            calls += await self._show(turn, st, now)
        for tid, turn in list(self.turns.items()):
            if turn.finished:
                self.turns.pop(tid, None)
                continue
            if self.hub.is_stopped(tid):
                await self.finish(tid, stopped=True)
                continue
            if now - turn.checked_at >= TERMINAL_CHECK_S:
                turn.checked_at = now
                t = self.gw.db.task(tid)
                if t is None or t["status"] in ("completed", "failed", "cancelled"):
                    if not self._final_pending(tid):
                        await self.finish(tid)
                    continue
            if (
                tid in live
                and not DRAFT_STOP_CONFIRMED
                and self.mode(turn.chat_id) == "draft"
                and turn.stop_msg_id is None
                and not turn.disabled
                and now - turn.started >= STOP_BUTTON_AFTER_S
            ):
                calls += await self._stop_message(turn)
        return calls

    def _final_pending(self, task_id: int) -> bool:
        """An agent reply for this task is still waiting in the outbox (the flush finishes it)."""
        row = self.gw.db.one(
            "SELECT 1 FROM outbound_message WHERE task_id=? AND kind LIKE 'agent:%' AND status IN"
            " ('pending','sending') LIMIT 1",
            (task_id,),
        )
        return row is not None

    async def _show(self, turn: Turn, st, now: float) -> int:
        text = render_draft(st.text, st.status)[:DRAFT_MAX_CHARS]
        changed = st.version != turn.sent_version
        mode = self.mode(turn.chat_id)
        if mode == "draft":
            due = changed or (now - turn.sent_at >= DRAFT_REFRESH_S)
            gap = DRAFT_MIN_INTERVAL_S
        else:
            due = changed or turn.placeholder_id is None
            gap = EDIT_MIN_INTERVAL_S
        if not due or now < self._chat_next.get(turn.chat_id, float("-inf")):
            return 0
        self._chat_next[turn.chat_id] = now + gap
        version = st.version
        ok = await (self._draft(turn, text) if mode == "draft" else self._edit(turn, text))
        if ok:
            turn.sent_version, turn.sent_at, turn.sent_text = version, now, text
        return 1

    async def _html(self, text: str) -> tuple[str, bool]:
        if not text:
            return "", False
        try:
            chunks = await asyncio.to_thread(render_chunks, text)
            return (chunks[0] if chunks else ""), True
        except Exception:  # noqa: BLE001 - converter bug: plain text
            return text[:DRAFT_MAX_CHARS], False

    async def _draft(self, turn: Turn, text: str) -> bool:
        body, is_html = await self._html(text)
        kw = {"parse_mode": PARSE_MODE} if is_html and body else {}
        try:
            await asyncio.wait_for(self._send_draft(turn, body, kw), CALL_TIMEOUT_S)
            return True
        except BadRequest as e:
            if is_html and is_parse_error(e):
                try:
                    plain = html_to_plain(body, limit=DRAFT_MAX_CHARS)
                    await asyncio.wait_for(self._send_draft(turn, plain, {}), CALL_TIMEOUT_S)
                    return True
                except Exception as e2:  # noqa: BLE001
                    e = e2  # noqa: PLW2901
            return await self._draft_failed(turn, e)
        except RetryAfter as e:
            turn.disabled = True
            log.warning("draft for task %s rate limited (%s); streaming stops for this turn", turn.task_id, e)
            return False
        except Exception as e:  # noqa: BLE001
            return await self._draft_failed(turn, e)

    async def _send_draft(self, turn: Turn, text: str, kw: dict) -> None:
        await self.bot.send_message_draft(
            chat_id=turn.chat_id,
            draft_id=int(turn.task_id),  # non-zero, stable per turn: the same draft animates
            text=text,
            message_thread_id=turn.thread_id,
            api_kwargs={"can_stop": True},
            **kw,
        )

    async def _draft_failed(self, turn: Turn, e: BaseException) -> bool:
        """A draft call failed (not a 429): this chat uses the edit fallback from now on."""
        if isinstance(e, RetryAfter):
            turn.disabled = True
            return False
        log.warning(
            "sendMessageDraft failed in chat %s (%s: %s); switching to the edit fallback",
            turn.chat_id,
            type(e).__name__,
            str(e)[:200],
        )
        self._mode[turn.chat_id] = "edit"
        turn.sent_version = -1  # the fallback shows the current text on its next pass
        return False

    async def _edit(self, turn: Turn, text: str) -> bool:
        shown = text or "…"
        try:
            if turn.placeholder_id is None:
                msg = await asyncio.wait_for(
                    self.gw.send_formatted(
                        turn.chat_id,
                        shown,
                        message_thread_id=turn.thread_id,
                        reply_markup=stop_markup(turn.task_id),
                    ),
                    CALL_TIMEOUT_S,
                )
                turn.placeholder_id = msg.message_id if msg is not None else None
                if turn.stop_msg_id is not None:  # the placeholder carries [Stop] now
                    await self._delete(turn.chat_id, turn.stop_msg_id)
                    turn.stop_msg_id = None
                return turn.placeholder_id is not None
            if shown == turn.sent_text:
                return True
            await asyncio.wait_for(
                self.gw.edit_formatted(
                    turn.chat_id, turn.placeholder_id, shown, reply_markup=stop_markup(turn.task_id)
                ),
                CALL_TIMEOUT_S,
            )
            return True
        except RetryAfter as e:
            turn.disabled = True
            log.warning("edit for task %s rate limited (%s); streaming stops for this turn", turn.task_id, e)
            return False
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return True
            turn.disabled = True
            log.warning("edit fallback for task %s failed: %s", turn.task_id, e)
            return False
        except Exception as e:  # noqa: BLE001
            log.warning("edit fallback for task %s failed: %s: %s", turn.task_id, type(e).__name__, e)
            return False

    async def _stop_message(self, turn: Turn) -> int:
        try:
            msg = await asyncio.wait_for(
                self.bot.send_message(
                    chat_id=turn.chat_id,
                    text="Working… tap Stop to cancel.",
                    message_thread_id=turn.thread_id,
                    reply_markup=stop_markup(turn.task_id),
                    disable_notification=True,
                ),
                CALL_TIMEOUT_S,
            )
            turn.stop_msg_id = msg.message_id
        except Exception as e:  # noqa: BLE001
            turn.stop_msg_id = -1  # do not try again for this turn
            log.info("[Stop] message for task %s not sent: %s", turn.task_id, type(e).__name__)
        return 1

    async def _delete(self, chat_id: int, message_id: int | None) -> None:
        if not message_id or message_id < 0:
            return
        try:
            await asyncio.wait_for(
                self.bot.delete_message(chat_id=chat_id, message_id=message_id), CALL_TIMEOUT_S
            )
        except Exception as e:  # noqa: BLE001 - cosmetic
            log.info("could not delete message %s: %s", message_id, type(e).__name__)

    # ---- end of a turn -----------------------------------------------------------------------------

    def placeholder_for(self, task_id: int | None) -> int | None:
        t = self.turns.get(task_id) if task_id is not None else None
        return t.placeholder_id if t is not None and not t.finished else None

    def used_placeholder(self, task_id: int | None) -> None:
        """The final reply replaced the placeholder (edit): nothing to delete at finish."""
        t = self.turns.get(task_id) if task_id is not None else None
        if t is not None:
            t.placeholder_id = None

    async def finish(self, task_id: int | None, stopped: bool = False) -> None:
        """The reply went out, or the turn was stopped/ended: forget the stream, remove 👀, delete
        the [Stop] message and an unused placeholder. Idempotent."""
        if task_id is None:
            return
        self.hub.drop_task(task_id)
        t = self.turns.get(task_id)
        if t is None or t.finished:
            return
        t.finished = True
        if t.reacted and t.user_message_id is not None:
            self._spawn(self._react(t.chat_id, t.user_message_id, None), f"unreact:{task_id}")
        await self._delete(t.chat_id, t.stop_msg_id)
        await self._delete(t.chat_id, t.placeholder_id)
        t.stop_msg_id = t.placeholder_id = None
        self.turns.pop(task_id, None)

    # ---- Stop --------------------------------------------------------------------------------------

    def _partial(self, task_id: int) -> str:
        st = self.hub.for_task(task_id)
        return (st.text or "").strip()[:PARTIAL_MAX] if st is not None else ""

    def _stopped_reply(self, ok: bool, why: str, partial: str) -> str:
        if not ok:
            return pilot_says(f"Could not stop it: {why}.")
        if partial:
            return pilot_says("Stopped. What I had so far:\n\n" + partial)
        return pilot_says("Stopped.")

    async def stop(self, task_id: int, actor: str, chat_id: int, thread_id: int | None, cid=None) -> bool:
        """Stop one turn (Coordinator.stop_task) and answer "Stopped." with the text so far."""
        partial = self._partial(task_id)
        ok, why, _ = self.gw.service.stop_task(task_id, actor)
        self.gw.service.reply(chat_id, thread_id, self._stopped_reply(ok, why, partial), cid)
        await self.finish(task_id, stopped=True)
        return ok

    def _running_here(self, chat_id: int, thread_id: int | None):
        s = self.gw.service
        topic = s.topic_for(chat_id, thread_id)
        conv = self.gw.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        t = self.gw.db.latest_open_task(conv["conversation_id"])
        if t is None or t["status"] not in ("assigned", "running", "reconciling", "leased"):
            return None
        return t

    async def on_stop_words(self, update: Update) -> bool:
        """'stop' / 'para' / 'detente' / 'cancela eso' alone in a topic whose turn is running: stop it.
        False (not handled) when the text is something else or nothing runs here."""
        m = update.message
        if m is None or not m.text or not self.enabled() or not is_stop_words(m.text):
            return False
        chat_id, thread_id = m.chat.id, m.message_thread_id
        t = self._running_here(chat_id, thread_id)
        if t is None:
            return False
        cid, done = self.gw._record_command(chat_id, thread_id, m.message_id, m.text.strip())
        if done:
            return True
        await self.stop(int(t["task_id"]), f"telegram:{int(m.from_user.id)}", chat_id, thread_id, cid)
        await self.gw.flush_outbox()
        return True

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return bool(data) and data.startswith(STOP_PREFIX)

    def _task_in_chat(self, task_id: int, chat_id: int) -> bool:
        t = self.gw.db.task(task_id)
        if t is None:
            return False
        conv = self.gw.db.conversation(t["conversation_id"])
        return conv is not None and int(conv["chat_id"]) == int(chat_id)

    async def on_callback(self, update: Update) -> None:
        """[Stop] button. The gateway already admitted only him in his private chat; the task must
        belong to this chat."""
        q = update.callback_query
        raw = (q.data or "")[len(STOP_PREFIX) :]
        msg = q.message
        chat = msg.chat if msg is not None else None
        if not (raw.isascii() and raw.isdigit()) or chat is None or not self._task_in_chat(int(raw), chat.id):
            await self.bot.answer_callback_query(q.id, text="Nothing to stop.")
            return
        tid = int(raw)
        t = self.gw.db.task(tid)
        if t is None or t["status"] in ("completed", "failed", "cancelled"):
            await self.bot.answer_callback_query(q.id, text="Already finished.")
            await self.finish(tid)
            return
        await self.bot.answer_callback_query(q.id, text="Stopping…")
        thread = msg.message_thread_id if msg is not None else None
        conv = self.gw.db.conversation(t["conversation_id"])
        await self.stop(tid, f"telegram:{int(q.from_user.id)}", chat.id, thread, conv["conversation_id"])
        await self.gw.flush_outbox()

    # ---- the draft's own stop control (Bot API 10.3) ---------------------------------------------

    @staticmethod
    def stopped_generation(update: Update) -> dict | None:
        """The raw `stopped_message_generation` object of an update, or None. PTB 22.8 does not
        know the field, so it lands in Update.api_kwargs."""
        raw = (getattr(update, "api_kwargs", None) or {}).get(STOP_UPDATE_FIELD)
        return raw if isinstance(raw, dict) else None

    async def on_stopped_generation(self, update: Update, raw: dict) -> str:
        """MessageGenerationStopped {chat, message_thread_id?, draft_id}: draft_id is the task id.
        Only his private chat; recorded like every update (dedupe, offset)."""
        gw = self.gw
        chat = raw.get("chat") if isinstance(raw.get("chat"), dict) else {}
        chat_id, ctype = chat.get("id"), chat.get("type")
        ok_chat = chat_id == gw.authorized_user_id and ctype == "private"
        payload = json.dumps(update.to_dict(), sort_keys=True) if ok_chat else "{}"
        if not gw.db.record_update(update.update_id, "stopped_generation", None, chat_id, payload):
            return "duplicate"
        if not ok_chat:
            gw.db.audit(
                f"telegram:{chat_id}",
                "telegram.stopped_generation",
                "rejected",
                entity=f"update:{update.update_id}",
            )
            gw.db.finish_update(update.update_id, "rejected")
            return "rejected"
        draft_id = raw.get("draft_id")
        thread = raw.get("message_thread_id")
        try:
            tid = int(draft_id)
        except (TypeError, ValueError):
            tid = 0
        if tid > 0 and self._task_in_chat(tid, chat_id):
            t = gw.db.task(tid)
            if t is not None and t["status"] not in ("completed", "failed", "cancelled"):
                conv = gw.db.conversation(t["conversation_id"])
                await self.stop(tid, f"telegram:{int(chat_id)}", chat_id, thread, conv["conversation_id"])
        gw.db.finish_update(update.update_id, "processed")
        await gw.flush_outbox()
        return "processed"

    # ---- the final reply (outbox) replaces the placeholder ----------------------------------------

    async def deliver_first_chunk(self, row, chunk: str, extra: dict, is_html: bool):
        """Edit fallback: the first chunk of the turn's final reply edits the placeholder (and drops
        its [Stop] button) instead of a new message. Returns the Message, or None to send normally
        (no placeholder, or the edit failed: the placeholder is then deleted)."""
        if not str(row["kind"] or "").startswith("agent:") or row["task_id"] is None:
            return None
        keys = row.keys()
        edit_id = (row["edit_message_id"] if "edit_message_id" in keys else None) or self.placeholder_for(
            row["task_id"]
        )
        if not edit_id:
            return None
        if "edit_message_id" in keys and not row["edit_message_id"]:
            self.gw.db.set_outbound_edit_id(row["id"], edit_id)  # a retry after a restart edits too
        markup = extra.get("reply_markup")
        try:
            if is_html:
                try:
                    msg = await self.bot.edit_message_text(
                        chat_id=row["chat_id"],
                        message_id=edit_id,
                        text=chunk,
                        parse_mode=PARSE_MODE,
                        reply_markup=markup,
                    )
                except BadRequest as e:
                    if not is_parse_error(e):
                        raise
                    msg = await self.bot.edit_message_text(
                        chat_id=row["chat_id"],
                        message_id=edit_id,
                        text=html_to_plain(chunk, limit=DRAFT_MAX_CHARS + 96),
                        reply_markup=markup,
                    )
            else:
                msg = await self.bot.edit_message_text(
                    chat_id=row["chat_id"], message_id=edit_id, text=chunk, reply_markup=markup
                )
        except RetryAfter:
            raise
        except TelegramError as e:
            log.warning("final reply of task %s could not replace its placeholder: %s", row["task_id"], e)
            if "edit_message_id" in keys:
                self.gw.db.set_outbound_edit_id(row["id"], None)  # the retry sends a new message
            await self._delete(row["chat_id"], edit_id)
            self.used_placeholder(row["task_id"])
            return None
        self.used_placeholder(row["task_id"])
        return msg if hasattr(msg, "message_id") else None
