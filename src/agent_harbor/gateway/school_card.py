"""Telegram side of the school brief's approval card (task 0112 S1): [Remind me n]. The checks
(the scope owner, private chat, the proposal's payload hash, single use) are in
school.on_tap; this adapter only answers the tap and drops the used button."""

from __future__ import annotations

from agent_harbor import school as S


class SchoolCard:
    def __init__(self, gateway):
        self.gw = gateway

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return S.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        text, ok = S.on_tap(
            self.gw.service, uid, chat.id if chat else None, chat.type if chat else None, q.data
        )
        await self.gw.bot.answer_callback_query(q.id, text=text[:190])
        if ok and msg is not None:
            try:  # cosmetic, best effort: the tapped button goes, the others stay
                await self.gw.bot.edit_message_reply_markup(
                    chat.id, msg.message_id, reply_markup=S.remaining_markup(self.gw.service.db, q.data)
                )
            except Exception:  # noqa: BLE001
                pass
        await self.gw.flush_outbox()
