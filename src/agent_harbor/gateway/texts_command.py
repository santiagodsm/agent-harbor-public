"""`/texts` (task 0108 M2; the design notes, 7.2). Plain code, no model.

- `/texts`: open "needs reply" items, suggested replies, likely spam of the day, muted chats.
- `/texts status`: watcher state, account check, last triage, SMS and group replies on or off.
- `/texts done <n>`, `/texts mute <n>`, `/texts unmute <n>`, `/texts junk <n>`, `/texts delete <n>`:
  Agent Harbor side only (mute, mark handled, filter); junk and delete answer with the one tap on
  the iPhone, because macOS cannot script them (handoff decision 3).
- `/texts reply <n> <words>`: his own words for that chat go to M4's send card (approval bound to
  the payload hash); nothing is sent from here.

Only the sender's own chats (person and scope from his Telegram user id).
"""

from __future__ import annotations

import logging

from agent_harbor import messages as TX
from agent_harbor import profile as PF
from agent_harbor.agents import pilot_says

log = logging.getLogger("agent_harbor.gateway.texts")

COMMANDS = ("texts",)
USAGE = (
    "Usage: /texts, /texts status, /texts done <n>, /texts mute <n>, /texts unmute <n>, /texts junk <n>,"
    " /texts delete <n>, /texts reply <n> <words>."
)
CHANGES = ("done", "mute", "unmute", "junk", "delete")


class TextsDesk:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def db(self):
        return self.gw.service.db

    def _who(self, uid) -> tuple[str, str] | None:
        person = PF.ProfileStore(self.db).person_for_user(uid) if uid is not None else None
        return (person, f"personal:{person}") if person else None

    async def on_command(self, update, cmd: str, rest: str) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        uid = m.from_user.id if m.from_user else None
        cid, done = self.gw._record_command(chat_id, thread_id, m.message_id, f"/{cmd} {rest}".strip()[:500])
        if done:
            return
        who = self._who(uid)
        text = "No texts for you here." if who is None else self.handle(who[0], who[1], rest.strip(), uid)
        self.db.enqueue_outbound(chat_id, thread_id, pilot_says(text), cid, None, "coordinator")
        await self.gw.flush_outbox()

    def handle(self, person: str, scope: str, rest: str, uid=None) -> str:
        words = rest.split()
        if not words:
            return TX.list_text(self.db, person, scope)[0]
        if words == ["status"]:
            return TX.status_text(self.db, person, scope)
        if words[0] in CHANGES and len(words) == 2 and words[1].lstrip("#").isdigit():
            n = int(words[1].lstrip("#"))
            return TX.change(self.db, person, scope, n, words[0], actor=f"telegram:{uid}")[1]
        if words[0] == "reply" and len(words) >= 3 and words[1].lstrip("#").isdigit():
            return self._reply(person, scope, int(words[1].lstrip("#")), rest.split(None, 2)[2])
        return USAGE

    def _reply(self, person: str, scope: str, chat: int, body: str) -> str:
        """His words (Telegram is T1) to M4's card; the recipient is that chat, from the table."""
        row = TX._owned_chat(self.db, person, scope, chat)
        if row is None:
            return f"No text chat #{chat} for you."
        if row["kind"] == "group":
            to, group = "", str(row["chat_guid"])
        else:
            import json

            handles = json.loads(row["participants"] or "[]")
            if len(handles) != 1:
                return f"Chat #{chat} has no single recipient; answer on your phone."
            to, group = str(handles[0]), ""
        try:
            res = TX.reply_card(  # round 2 (0118 a): a real [Send] [Edit] [No] card on a chat task
                self.gw.service, person, scope, to=to, chat=group, body=body.strip(), chat_ref=chat,
                caller=row["caller"], origin="/texts reply",
            )
        except Exception:  # noqa: BLE001 - M4 broken: say so, nothing sent
            log.exception("texts reply card")
            return "The send card is not working right now; nothing was sent."
        if not res.available:
            return "Sending texts is not set up yet; nothing was sent. Answer on your phone."
        return res.text if res.ok else f"Not sent: {res.text}"
