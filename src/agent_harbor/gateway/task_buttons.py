"""[Run again] [Drop] [Details] on plain task notices (task 0143, agent_harbor.task_cards).

The same coordinator paths as /retry <n>, /stop <n> and /task <n> full, so a button press and a
typed command are the same operation with the same checks. The gateway already admitted only
The owner in his private chat; here the task must also belong to the chat the button is in.
"""

from __future__ import annotations

from agent_harbor import task_cards as TC
from agent_harbor.agents import pilot_says


class TaskButtons:
    def __init__(self, gateway):
        self.gw = gateway

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return TC.is_callback(data)

    def _in_chat(self, task_id: int, chat_id: int) -> bool:
        t = self.gw.db.task(task_id)
        if t is None:
            return False
        conv = self.gw.db.conversation(t["conversation_id"])
        return conv is not None and int(conv["chat_id"]) == int(chat_id)

    def tap(self, uid, chat_id, chat_type, thread_id, data) -> tuple[str, bool]:
        """(short answer, whether the buttons should go). Posts the command's own reply."""
        s = self.gw.service
        parsed = TC.parse(data)
        if (
            parsed is None
            or uid != self.gw.authorized_user_id
            or chat_type != "private"
            or chat_id != uid
            or not self._in_chat(parsed[1], chat_id)
        ):
            s.db.audit(f"telegram:{uid}", "task.button", "rejected", metadata={"data": str(data)[:40]})
            return "Unknown button.", False
        action, tid = parsed
        actor = f"telegram:{uid}"
        if action == TC.DETAILS:
            text, done = s.task_text(f"{tid} full"), False
        elif action == TC.RETRY:
            text = s.retry_text(str(tid), actor)
            done = "Queued again" in text
        else:
            ok, why, _kids = s.stop_task(tid, actor)
            text = pilot_says("Dropped. It will not run again." if ok else f"Not dropped: {why}.")
            done = ok
        t = s.db.task(tid)
        conv = s.db.conversation(t["conversation_id"]) if t is not None else None
        if conv is not None:
            s.reply(chat_id, thread_id, text, conv["conversation_id"], tid)
        s.db.audit(actor, "task.button", "ok", entity=f"task:{tid}", metadata={"action": action})
        return ({TC.DETAILS: "Details below.", TC.RETRY: "Running it again.", TC.STOP: "Dropped."}[action]
                if done or action == TC.DETAILS else "See the note below."), done

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        note, done = self.tap(
            uid,
            chat.id if chat else None,
            chat.type if chat else None,
            msg.message_thread_id if msg is not None else None,
            q.data,
        )
        await self.gw.bot.answer_callback_query(q.id, text=note[:190])
        if done and msg is not None:
            try:  # the notice is handled: drop its buttons (cosmetic, best effort)
                await self.gw.bot.edit_message_reply_markup(chat.id, msg.message_id, reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
        await self.gw.flush_outbox()
