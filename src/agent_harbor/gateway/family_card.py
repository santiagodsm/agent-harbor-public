"""Telegram side of the Family Folder question card (task 0140 WP9): [option] / [Later]. The checks
(his own user, private chat, the card's hash, single use) are in family_folder.on_tap; this adapter
only answers the tap and removes the buttons once answered."""

from __future__ import annotations

from agent_harbor import family_folder as FF


def is_callback(data: str | None) -> bool:
    return FF.is_callback(data) or (isinstance(data, str) and data.startswith(FF.CB_UNDO))


async def on_callback(gw, update) -> None:
    q = update.callback_query
    msg = q.message
    chat = msg.chat if msg is not None else None
    uid = q.from_user.id if q.from_user else None
    if str(q.data or "").startswith(FF.CB_UNDO):  # task 0141: [Not an answer] after a typed answer
        try:
            qid = int(str(q.data)[len(FF.CB_UNDO) :])
        except ValueError:
            await gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        note = FF.undo_typed(gw.service, uid, chat.type if chat else None, qid)
        await gw.bot.answer_callback_query(q.id, text=note[:190])
        await gw.flush_outbox()
        return
    text, ok = FF.on_tap(gw.service, uid, chat.id if chat else None, chat.type if chat else None, q.data)
    await gw.bot.answer_callback_query(q.id, text=text[:190])
    if ok and msg is not None:
        try:  # cosmetic: the card's buttons go after an answer or [Later]
            await gw.bot.edit_message_reply_markup(chat.id, msg.message_id, reply_markup=None)
        except Exception:  # noqa: BLE001
            pass
    await gw.flush_outbox()


async def on_message(gw, update) -> bool:
    """Task 0141: a typed answer to a question card (a reply to it, or a short message right after
    it). True when it was taken as the answer."""
    from agent_harbor.awareness import switches as SW
    from agent_harbor.coordinator.service import pilot_says

    if not SW.enabled(FF.SWITCH):
        return False
    m = update.message
    if m is None or not m.text:
        return False
    r = m.reply_to_message
    reply_to = r.message_id if r is not None and r.message_id != m.message_thread_id else None
    uid = m.from_user.id if m.from_user else None
    note = FF.on_text(gw.service, uid, m.chat.id, m.chat.type, m.message_thread_id, m.text.strip(), reply_to)
    if note is None:
        return False
    qid = FF.last_typed(gw.db)
    gw.db.enqueue_outbound(
        m.chat.id,
        m.message_thread_id,
        pilot_says(note),
        None,
        None,
        "family_folder:typed",
        reply_markup=FF.undo_markup(qid) if qid else None,
    )
    await gw.flush_outbox()
    return True
