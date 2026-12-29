"""Telegram side of Ask-the owner (task 0033, the design notes).

The question itself is queued by the coordinator (agent_harbor.ask.AskDesk.park) as a Pilot message
with buttons in the task's own topic. This module handles what the owner sends back:

- a button (`ask:<id>:<code>:<hash prefix>`): option, Approve/Reject, or Stop the task;
- a text answer: a reply to the question message, or a plain message in a topic that has exactly
  one pending question that takes text (with two or more pending, only a real reply counts).

Every answer is re-checked by AskDesk.answer (user from the scope, private chat, payload hash,
single use, expiry, task still parked). After an accepted answer the question message is edited to
show the answer and lose its buttons (cosmetic, best effort). A text that looks like a password or
key is never stored or relayed.
"""

from __future__ import annotations

import logging

from telegram.error import TelegramError

from agent_harbor import ask
from agent_harbor.agents import pilot_says

log = logging.getLogger("agent_harbor.gateway.ask")


class AskTopic:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def service(self):
        return self.gw.service

    @property
    def db(self):
        return self.gw.service.db

    @property
    def desk(self) -> ask.AskDesk:
        return self.gw.service.asks

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return ask.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        parsed = ask.parse_callback(q.data)
        if parsed is None:
            self.db.audit(f"telegram:{uid}", "ask.answer", "rejected", metadata={"reason": "unknown button"})
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        ask_id, code, hprefix = parsed
        note, ok = self.desk.answer(
            uid, chat.id if chat else None, chat.type if chat else None, ask_id, code, hprefix
        )
        await self.gw.bot.answer_callback_query(q.id, text=note[:190])
        if ok:
            await self._mark_answered(ask_id)
        await self.gw.flush_outbox()

    async def on_message(self, update) -> bool:
        """True if the message answered (or tried to answer) a pending question in its topic."""
        m = update.message
        chat_id, thread_id, text = m.chat.id, m.message_thread_id, m.text.strip()
        topic = self.service.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        cid = int(conv["conversation_id"])
        r = m.reply_to_message
        # inside a topic every message "replies" to the topic's root message; only a real reply counts
        reply_to = r.message_id if r is not None and r.message_id != thread_id else None
        which, row = self._target(cid, reply_to)
        if row is None:
            return False
        if self.db.inbound_message_exists(cid, m.message_id):
            return True  # handled before a crash (recovery replays the update)
        uid = m.from_user.id if m.from_user else None
        # task 0064: a project program's question (channel_ask) takes text the same way
        desk = self.service.channel if which == "channel" else self.desk
        # his raw words (review r2 minor): a text card's [Edit] sends them exactly; every other
        # answer path strips them itself
        note, ok = desk.answer(uid, chat_id, m.chat.type, int(row["ask_id"]), None, None, text=m.text)
        secret = ask.looks_like_secret(text, row["question"])
        with self.db.tx():
            # the answer is part of the conversation; a secret-looking text is never stored
            self.db.add_message(
                cid,
                "in",
                "user",
                "[not stored: looked like a password or key]" if secret else text,
                telegram_message_id=m.message_id,
            )
            if not ok:
                self.service.reply(chat_id, thread_id, pilot_says(note), cid)
        if ok:
            if which == "channel":
                await self.gw.channel.mark_answered(int(row["ask_id"]))
            else:
                await self._mark_answered(int(row["ask_id"]))
        return True

    def _target(self, cid: int, reply_to: int | None):
        """Which pending question a text answers: the one it replies to (a task's question or a
        project program's, task 0064), else the only pending text question of Shelly's tasks in the
        topic; with two or more pending, only a real reply counts. ("task"|"channel", row) or (None, None).

        Task 0071 (review fix 7): a program's free-text question is answered ONLY by a reply to that
        question's message. A plain message in the topic goes to Shelly (her pending question, or a new
        task), so "skip item 3 this week" meant for Shelly never becomes the program's answer."""
        r = self.desk.replied(cid, reply_to)
        if r is not None:
            return "task", r
        r = self.service.channel.replied(cid, reply_to)
        if r is not None:
            return "channel", r
        tasks = self.desk.pending_text(cid)
        if len(tasks) != 1:
            return None, None
        return "task", tasks[0]

    async def strip_cancelled(self, task_id: int) -> None:
        """Review r2b minor 2: texting-off cancelled this task's text card(s) and told him in the
        topic; edit each such card ("Stopped.", no buttons). Best effort."""
        rows = self.db.query(
            "SELECT ask_id FROM ask_request WHERE task_id=? AND status='cancelled' AND send_action=?",
            (int(task_id), ask.MC.ACTION),
        )
        for r in rows:
            await self._mark_answered(int(r["ask_id"]))

    async def _mark_answered(self, ask_id: int) -> None:
        """Edit the question message: show the answer, drop the buttons. Best effort."""
        row = self.desk.row(ask_id)
        if row is None or row["outbound_id"] is None:
            return
        o = self.db.one("SELECT * FROM outbound_message WHERE id=?", (row["outbound_id"],))
        if o is None or o["status"] != "sent" or not o["telegram_message_id"]:
            return
        if row["status"] == "cancelled":
            tail = "Stopped."
        elif row["answer_choice"] is not None:
            tail = f"Answered: {row['answer_choice']}."
        else:
            tail = "Answered by text."
        try:
            await self.gw.edit_formatted(o["chat_id"], o["telegram_message_id"], f"{o['text']}\n\n{tail}")
        except TelegramError as e:
            log.info("ask %s: question message not edited: %s", ask_id, type(e).__name__)
