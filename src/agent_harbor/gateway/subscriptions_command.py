"""`/subscriptions` and the subscriptions Ask card buttons (task 0114 S3; handoff 2026-10-29 section 5
item 5 S3). Plain code, no model (CLAUDE.md Rule 1). Reads and changes go through the engine desk
(`EngineDesk.call`, origin 'command'), so a tap or a command is the same operation and audit row
as his words.

- `/subscriptions`: what his receipts show (subscriptions and trials).
- `/subscriptions all` | `asking`: everything (one-time, installments, refunds, duplicates) | what
  waits for his answer.
- `/subscriptions <n>`: one, with its evidence (dates and kinds; Message-IDs stay in the DB).
- `/subscriptions yes|no|onetime <n>`: his answer; `/subscriptions cancel <n>`: the supervised
  cancellation steps and an action item (nothing is cancelled automatically).
- `/subscriptions scan`: queue the next receipts step now (bounded like the daily one).
- Buttons `sb:...` (subscriptions.on_tap re-checks his user, his private chat and the hash).

Registered in gateway/telegram_gateway.py: import, SPECIAL_COMMANDS, MENU, the desk, the command and
the callback dispatch (one line each).
"""

from __future__ import annotations

import logging

from agent_harbor import profile as PF
from agent_harbor import subscriptions as SUB
from agent_harbor.agents import pilot_says
from agent_harbor.engine import act

log = logging.getLogger("agent_harbor.gateway.subscriptions")

COMMANDS = ("subscriptions",)
MENU = ("subscriptions", "Subscriptions found in your receipts")
USAGE = (
    "Usage: /subscriptions [all|asking], /subscriptions <n>, /subscriptions yes|no|onetime <n>, "
    "/subscriptions cancel <n>, /subscriptions scan."
)
_ANSWERS = {"yes": "yes", "no": "no", "onetime": "one_time", "one-time": "one_time", "cancel": "cancel"}


class SubscriptionsDesk:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def db(self):
        return self.gw.service.db

    def _say(self, chat_id, thread_id, cid, text: str, markup=None) -> None:
        self.db.enqueue_outbound(
            chat_id, thread_id, pilot_says(text), cid, None, "coordinator", reply_markup=markup
        )

    def _who(self, uid, chat_id, chat_type) -> tuple[str, str] | None:
        """(person, scope) for his own Telegram user in his private chat, else None."""
        person = PF.ProfileStore(self.db).person_for_user(uid) if uid is not None else None
        if person is None or chat_type != "private" or chat_id != uid:
            return None
        return person, f"personal:{person}"

    async def on_command(self, update, cmd: str, rest: str) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        uid = m.from_user.id if m.from_user else None
        cid, done = self.gw._record_command(chat_id, thread_id, m.message_id, f"/{cmd} {rest}".strip()[:500])
        if done:
            return
        who = self._who(uid, chat_id, m.chat.type)
        if who is None:
            self._say(chat_id, thread_id, cid, "Subscriptions are shown only in your private chat.")
        else:
            self._say(
                chat_id, thread_id, cid, self.handle(who[0], who[1], rest.strip(), cid, update.update_id)
            )
        await self.gw.flush_outbox()

    def handle(self, person: str, scope: str, rest: str, cid=None, update_id=None) -> str:
        desk = self.gw.service.engine_desk
        ctx = act.CallContext(act.DEFAULT_CALLER, scope, person, person, "command", None, cid)
        words = rest.lower().split()
        rid = f"tg:{update_id}" if update_id is not None else None
        if not words or words[0] in ("all", "asking", "active"):
            if len(words) > 1:
                return USAGE
            return desk.call(ctx, "subscription_list", {"status": words[0] if words else "active"}).text
        if words[0] == "scan" and len(words) == 1:
            return SUB.scan(self.gw.service, person, scope, caller=act.DEFAULT_CALLER).text
        if len(words) == 1 and words[0].lstrip("#").isdigit():
            return desk.call(ctx, "subscription_list", {"id": int(words[0].lstrip("#"))}).text
        if len(words) == 2 and words[0] in _ANSWERS and words[1].lstrip("#").isdigit():
            args = {"id": int(words[1].lstrip("#")), "answer": _ANSWERS[words[0]]}
            return desk.call(ctx, "subscription_answer", args, request_id=rid).text
        return USAGE

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return SUB.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        text, ok = SUB.on_tap(
            self.gw.service, uid, chat.id if chat else None, chat.type if chat else None, q.data
        )
        await self.gw.bot.answer_callback_query(q.id, text=text[:190])
        parsed = SUB.parse_callback(q.data)
        if ok and msg is not None and parsed is not None:
            await self._shrink(chat.id, msg, parsed)
        await self.gw.flush_outbox()

    async def _shrink(self, chat_id, msg, parsed) -> None:
        """The answered row goes; after [Skip the rest] (or the last row) the buttons go. Cosmetic."""
        try:
            rows = msg.reply_markup.to_dict()["inline_keyboard"] if msg.reply_markup else []
        except Exception:  # noqa: BLE001
            rows = []
        kind, ident = parsed[0], parsed[1]
        keep = []
        if kind == "a":
            keep = [
                r
                for r in rows
                if not any(str(b.get("callback_data") or "").startswith(f"{SUB.CB}a:{ident}:") for b in r)
            ]
            if not any(str(b.get("callback_data") or "").startswith(f"{SUB.CB}a:") for r in keep for b in r):
                keep = []
        try:
            await self.gw.bot.edit_message_reply_markup(
                chat_id, msg.message_id, reply_markup={"inline_keyboard": keep} if keep else None
            )
        except Exception:  # noqa: BLE001 - cosmetic
            pass
