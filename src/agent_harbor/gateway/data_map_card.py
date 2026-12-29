"""Telegram side of the data map card (task 0082, A2b; the design notes).

[Looks right] / [Fix] on the card and [Shared] / [Just me] on the per-list questions. The checks
(his own user, private chat, the card's hash, single use) are in awareness/data_map.on_tap.
"""

from __future__ import annotations

from agent_harbor.awareness import data_map as DM


class DataMapCard:
    def __init__(self, gateway):
        self.gw = gateway

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return DM.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        text, ok = DM.on_tap(
            self.gw.service, uid, chat.id if chat else None, chat.type if chat else None, q.data
        )
        await self.gw.bot.answer_callback_query(q.id, text=text[:190])
        parsed = DM.parse_callback(q.data)
        if ok and msg is not None and parsed is not None and parsed[0] != "fx":
            try:  # the buttons go so they are not pressed again (cosmetic, best effort)
                await self.gw.bot.edit_message_reply_markup(chat.id, msg.message_id, reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
        if ok and chat is not None and parsed is not None and parsed[0] in ("ok", "fx"):
            from agent_harbor.coordinator.service import pilot_says

            thread_id = getattr(msg, "message_thread_id", None)
            topic = self.gw.service.topic_for(chat.id, thread_id)
            cid = self.gw.db.conversation_for(chat.id, thread_id, topic.key, topic.name, topic.target)[
                "conversation_id"
            ]
            self.gw.db.enqueue_outbound(chat.id, thread_id, pilot_says(text), cid, None, "coordinator")
        await self.gw.flush_outbox()
