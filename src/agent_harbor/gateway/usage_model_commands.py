"""/usage and /model in Telegram (task 0141).

/usage: month-to-date API spend vs the budget, today, by model, fast vs subscription turns, and the
link to the usage page (usage/summary.py). /model: the chat model (chat_model.py) with one button
per choice (auto, sonnet, opus; never Haiku). A tap counts only from the owner in his private chat.
"""

from __future__ import annotations

import asyncio
import logging

from agent_harbor import chat_model
from agent_harbor.coordinator.service import pilot_says
from agent_harbor.usage import summary

log = logging.getLogger("agent_harbor.gateway.usage_model_commands")

COMMANDS = ("usage", "model")
MENU = (
    ("usage", "API spend this month, by model and path"),
    ("model", "Choose the chat model: auto, Sonnet or Opus"),
)


def is_callback(data: str | None) -> bool:
    return bool(data) and str(data).startswith(chat_model.CB)


async def on_command(gw, update, cmd: str, rest: str) -> None:
    m = update.message
    chat_id, thread_id = m.chat.id, m.message_thread_id
    cid, done = gw._record_command(chat_id, thread_id, m.message_id, m.text or f"/{cmd}")
    if done:
        return
    markup = None
    if cmd == "usage":
        try:
            body = await asyncio.to_thread(summary.text, gw.db)
        except Exception:  # noqa: BLE001
            log.exception("/usage failed")
            body = f"Usage cannot be read right now. Details: {summary.USAGE_URL}"
    else:
        arg = (rest or "").strip().lower()
        if arg:
            if m.chat.type != "private":
                body = "Change the model in your private chat with me."
            else:
                body = chat_model.set_model(gw.db, arg, f"telegram:{int(m.from_user.id)}")
        else:
            body = chat_model.text(gw.db)
        markup = chat_model.markup(gw.db)
    gw.db.enqueue_outbound(
        chat_id, thread_id, pilot_says(body), cid, None, f"command:{cmd}", reply_markup=markup
    )
    await gw.flush_outbox()


async def on_callback(gw, update) -> None:
    q = update.callback_query
    msg = q.message
    choice = str(q.data or "")[len(chat_model.CB) :]
    owner = int(gw.service.cfg.authorized_user_id)
    if q.from_user is None or int(q.from_user.id) != owner or msg is None or msg.chat.type != "private":
        await gw.bot.answer_callback_query(q.id, text="Only Owner can change this, in his private chat.")
        return
    note = chat_model.set_model(gw.db, choice, f"telegram:{int(q.from_user.id)}")
    await gw.bot.answer_callback_query(q.id, text=note[:190])
    try:
        await gw.bot.edit_message_text(
            pilot_says(chat_model.text(gw.db)),
            chat_id=msg.chat.id,
            message_id=msg.message_id,
            reply_markup=chat_model.markup(gw.db),
        )
    except Exception:  # noqa: BLE001 - cosmetic
        pass
