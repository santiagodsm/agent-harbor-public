"""Telegram side of the engine operations (W14, the design notes).

- [Undo] buttons (`eng:u:<action id>:<hash prefix>`) on the confirmation lines: EngineDesk.undo
  re-checks the user (the owner only, private chat), the payload hash, single use and age.
- "handle this" / "encárgate" as a reply to a message (or followed by pasted text): EngineDesk.
  handle_this opens a matter at once and queues a hand-off task for Shelly (PA 3).

The Matters topic, its cards and the /matters /matter /jobs /job /watch commands are W13's; they
call the same EngineDesk (`command`, `submit_words`), so a change by command and by words is the
same operation.
"""

from __future__ import annotations

from agent_harbor.engine import act


class EngineButtons:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def desk(self) -> act.EngineDesk:
        return self.gw.service.engine_desk

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return act.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        note, ok = self.desk.undo(uid, chat.id if chat else None, chat.type if chat else None, q.data)
        await self.gw.bot.answer_callback_query(q.id, text=note[:190])
        if ok and msg is not None:
            try:  # drop the button so it is not pressed again (cosmetic, best effort)
                await self.gw.bot.edit_message_reply_markup(chat.id, msg.message_id, reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
        await self.gw.flush_outbox()

    async def on_message(self, update) -> bool:
        """True if the message was a hand-off ("handle this") and has been taken care of."""
        m = update.message
        text = (m.text or "").strip()
        if act.HANDLE_RE.match(text) is None:
            return False
        r = m.reply_to_message
        thread_id = m.message_thread_id
        # inside a topic every message "replies" to the topic's root; only a real reply counts
        real = r is not None and r.message_id != thread_id
        replied_text = ((r.text or r.caption or "") if real else "") or None
        replied_id = r.message_id if real else None
        if real and self.gw.db.one(
            "SELECT 1 FROM ask_request a JOIN outbound_message o ON o.id = a.outbound_id"
            " WHERE o.chat_id=? AND o.telegram_message_id=?",
            (m.chat.id, replied_id),
        ):
            return False  # a reply to an Ask question is its answer, not a hand-off
        handled = self.desk.handle_this(
            m.chat.id, thread_id, text, replied_text, update.update_id, m.message_id, replied_id
        )
        if handled:
            await self.gw.flush_outbox()
        return handled
