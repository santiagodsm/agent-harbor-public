"""Telegram side of the project channel (task 0064; desk in coordinator/channel.py, OPERATIONS 33).

- For the desk: create the project topic on a program's first post (the /projects code path, so the
  binding is the same one a /projects pick makes), send documents, flush the outbox.
- Buttons of a program's question (`pca:<id>:<code>:<hash prefix>`): option or Dismiss, re-checked by
  ChannelDesk.answer (user, private chat, hash, single use, expiry). Free-text answers are routed by
  AskTopic (one place decides which pending question a text answers).
- The owner's ordinary messages in a channel's topic: Shelly in the folder, as for any project topic,
  with a preamble holding the program's recent posts and where his instructions must be recorded.
"""

from __future__ import annotations

import logging

from telegram import InputFile
from telegram.error import BadRequest, TelegramError

from agent_harbor.coordinator import channel as C
from agent_harbor.gateway.topic_repair import topic_error
from agent_harbor.project_topics import DEFAULT_SCOPE, binding_by_thread

log = logging.getLogger("agent_harbor.gateway.channel")


class ChannelTopic:
    def __init__(self, gateway):
        self.gw = gateway
        gateway.service.channel.attach(self)

    @property
    def service(self):
        return self.gw.service

    @property
    def db(self):
        return self.gw.service.db

    @property
    def desk(self) -> C.ChannelDesk:
        return self.gw.service.channel

    # ---- adapter used by the desk ------------------------------------------------------------------

    async def ensure_topic(self, channel) -> int:
        note = "Its program also posts here (project channel); your replies go to Shelly in the folder."
        return await self.gw.projects.ensure_topic(
            self.desk.chat_id, C.ChannelDesk.ref(channel), f"channel:{channel['slug']}", note
        )

    async def send_document(self, chat_id: int, thread: int, filename: str, data: bytes, caption: str) -> int:
        """One document into the topic. A closed or deleted topic is repaired once (task 0021);
        if it still refuses, the document goes to the main chat (never lost)."""

        async def send(t):
            return await self.gw.bot.send_document(
                chat_id=chat_id,
                document=InputFile(data, filename=filename),
                caption=caption,
                message_thread_id=t,
            )

        try:
            msg = await send(thread)
        except BadRequest as e:
            kind = topic_error(e)
            if kind is None:
                raise
            new = await self.gw.topics.repair(chat_id, thread, kind)
            if new is None:
                await self.gw.topics.fallback_note(chat_id, self.gw.topics.topic_name(chat_id, thread))
            msg = await send(new)
        return int(msg.message_id)

    async def flush(self) -> None:
        await self.gw.flush_outbox()

    # ---- buttons -----------------------------------------------------------------------------------

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return C.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        parsed = C.parse_callback(q.data)
        if parsed is None:
            self.db.audit(
                f"telegram:{uid}", "channel.answer", "rejected", metadata={"reason": "unknown button"}
            )
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        ask_id, code, hprefix = parsed
        note, ok = self.desk.answer(
            uid, chat.id if chat else None, chat.type if chat else None, ask_id, code, hprefix
        )
        await self.gw.bot.answer_callback_query(q.id, text=note[:190])
        if ok:
            await self.mark_answered(ask_id)
        await self.gw.flush_outbox()

    async def mark_answered(self, ask_id: int) -> None:
        """Edit the question message: show the answer, drop the buttons. Best effort."""
        row = self.desk.row(ask_id)
        if row is None or row["outbound_id"] is None:
            return
        o = self.db.one("SELECT * FROM outbound_message WHERE id=?", (row["outbound_id"],))
        if o is None or o["status"] != "sent" or not o["telegram_message_id"]:
            return
        if row["status"] == "cancelled":
            tail = "Dismissed."
        elif row["answer_choice"] is not None:
            tail = f"Answered: {row['answer_choice']}."
        else:
            tail = "Answered by text."
        try:
            await self.gw.edit_formatted(o["chat_id"], o["telegram_message_id"], f"{o['text']}\n\n{tail}")
        except TelegramError as e:
            log.info("channel ask %s: question message not edited: %s", ask_id, type(e).__name__)

    # ---- the owner's messages in a channel's topic ---------------------------------------------------

    async def on_chat(self, update) -> bool:
        """True when the message was in a project channel's topic and went to Shelly with the
        channel preamble; False for every other topic (normal routing)."""
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        b = binding_by_thread(self.db, DEFAULT_SCOPE, chat_id, thread_id)
        ch = self.desk.for_binding(b)
        if ch is None:
            return False
        pre = self.desk.preamble(ch)
        tid = self.service.submit_chat(
            chat_id, thread_id, m.text.strip(), update.update_id, m.message_id, preamble=pre
        )
        await self.gw._typing(chat_id, thread_id, tid)
        return True
