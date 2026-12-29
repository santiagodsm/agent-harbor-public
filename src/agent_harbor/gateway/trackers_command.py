"""`/trackers`, `/tracker <n>` and the tracker buttons (task 0088 A9; the design notes,
5.4 steps 3 and 8).

Plain code, no model (CLAUDE.md Rule 1). Reads and changes go through the engine desk
(`EngineDesk.call`, origin 'command'), so a tap is the same operation and audit row as his words.

- `/trackers`: his trackers with their state.
- `/tracker <n>`: the note and the entries, [Wrong n] per entry, [Refresh] [Pause|Resume] [Archive].
  `/tracker <n> all` also lists what was left out.
- Buttons `tk:...` (awareness/trackers.callback): the Ask card's [Vacation] [Not vacation] [Part]
  and [Skip the rest], [Wrong n], and the tracker row. Checks (his own user in his private chat,
  the hash bound to the entry or tracker) are in awareness/trackers.on_tap.
"""

from __future__ import annotations

import json
import logging

from agent_harbor import profile as PF
from agent_harbor.agents import pilot_says
from agent_harbor.awareness import trackers as TR
from agent_harbor.engine import act

log = logging.getLogger("agent_harbor.gateway.trackers")

COMMANDS = ("trackers", "tracker")
USAGE = "Usage: /trackers, /tracker <n>, /tracker <n> all."


class TrackersDesk:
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
            self._say(chat_id, thread_id, cid, "No trackers for you here.")
        else:
            self.handle(who[0], who[1], cmd, rest.strip(), chat_id, thread_id, cid)
        await self.gw.flush_outbox()

    def handle(self, person: str, scope: str, cmd: str, rest: str, chat_id, thread_id, cid) -> None:
        desk = self.gw.service.engine_desk
        ctx = act.CallContext(act.DEFAULT_CALLER, scope, person, person, "command", None, cid)
        words = rest.split()
        if cmd == "trackers" or not words:
            res = desk.call(ctx, "tracker_list", {})
            self._say(chat_id, thread_id, cid, res.text)
            return
        if (
            not words[0].isdigit()
            or len(words) > 2
            or (len(words) == 2 and words[1] not in ("all", "unsure"))
        ):
            self._say(chat_id, thread_id, cid, USAGE)
            return
        res = desk.call(
            ctx, "tracker_show", {"id": int(words[0]), "entries": words[1] if len(words) == 2 else "in"}
        )
        markup = None
        if res.status == "ok":
            t = self.db.one("SELECT * FROM tracker WHERE tracker_id=?", (int(words[0]),))
            if t is not None:
                markup = TR.show_markup(self.db, t, res.data)
        self._say(chat_id, thread_id, cid, res.text, markup)

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return TR.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        text, ok = TR.on_tap(
            self.gw.service, uid, chat.id if chat else None, chat.type if chat else None, q.data
        )
        await self.gw.bot.answer_callback_query(q.id, text=text[:190])
        parsed = TR.parse_callback(q.data)
        if ok and msg is not None and parsed is not None and parsed[0] in ("a", "s"):
            await self._shrink_card(chat.id, msg, parsed)
        if ok and chat is not None:
            thread_id = getattr(msg, "message_thread_id", None)
            topic = self.gw.service.topic_for(chat.id, thread_id)
            cid = self.db.conversation_for(chat.id, thread_id, topic.key, topic.name, topic.target)[
                "conversation_id"
            ]
            self.db.enqueue_outbound(chat.id, thread_id, pilot_says(text), cid, None, "coordinator")
        await self.gw.flush_outbox()

    async def _shrink_card(self, chat_id, msg, parsed) -> None:
        """The answered row goes; after [Skip the rest] (or the last row) the buttons go. Best effort."""
        try:
            rows = (
                json.loads(json.dumps(msg.reply_markup.to_dict()))["inline_keyboard"]
                if msg.reply_markup
                else []
            )
        except Exception:  # noqa: BLE001
            rows = []
        kind, ident = parsed[0], parsed[1]
        if kind == "a":
            keep = [
                r
                for r in rows
                if not any(str(b.get("callback_data") or "").startswith(f"tk:a:{ident}:") for b in r)
            ]
        else:
            keep = []
        if keep and not any(str(b.get("callback_data") or "").startswith("tk:a:") for r in keep for b in r):
            keep = []  # only [Skip the rest] left
        try:
            await self.gw.bot.edit_message_reply_markup(
                chat_id, msg.message_id, reply_markup={"inline_keyboard": keep} if keep else None
            )
        except Exception:  # noqa: BLE001 - cosmetic
            pass
