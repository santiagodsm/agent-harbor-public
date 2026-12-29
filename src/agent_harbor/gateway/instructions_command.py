"""`/instructions` and the standing-instruction cards' buttons (task 0080, A3; design 3).

- `/instructions`: the active and paused ones by domain, each with [Pause|Resume] [Remove] [History].
- `/instructions add [<domain>] <text>`: a proposal card (source 'command').
- `/instructions edit <n> <text>`: a new version of n as a proposal card.
- `/instructions history <n>`, `/instructions pause|resume|remove <n>`.
- Buttons `in:<kind>:<id>:<hash12>`: Approve / Edit / No on a card, Undo on a confirmation, and
  the list buttons. Every tap is checked in awareness.instructions (owner of the row's scope, his
  private chat, hash prefix matches the recomputed payload hash).

Thin adapter: the logic is in agent_harbor.awareness.instructions. Plain code, no model.
"""

from __future__ import annotations

import logging

from agent_harbor.agents import pilot_says
from agent_harbor.awareness import instructions as IN

log = logging.getLogger("agent_harbor.gateway.instructions")

COMMANDS = ("instructions",)
USAGE = (
    "Usage: /instructions, /instructions add [domain] <text>, /instructions edit <n> <text>, "
    "/instructions history <n>, /instructions pause|resume|remove <n>. Domains: "
    + ", ".join(IN.DOMAINS)
    + "."
)
_MOVES = {"pause": "pause", "resume": "resume", "remove": "remove", "delete": "remove"}
_TAP_MOVES = {"p": "pause", "s": "resume", "r": "remove", "x": "restore"}


class InstructionsDesk:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def db(self):
        return self.gw.service.db

    def _who(self, uid) -> tuple[str, str] | None:
        """(person, scope) of the Telegram user, from the profile (never from text)."""
        from agent_harbor import profile as PF

        person = PF.ProfileStore(self.db).person_for_user(uid)
        return (person, f"personal:{person}") if person else None

    def _say(self, chat_id, thread_id, cid, text: str, markup=None) -> None:
        self.db.enqueue_outbound(
            chat_id, thread_id, pilot_says(text), cid, None, "coordinator", reply_markup=markup
        )

    # ---- the command ------------------------------------------------------------------------------

    async def on_command(self, update, rest: str) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        uid = m.from_user.id if m.from_user else None
        cid, done = self.gw._record_command(
            chat_id, thread_id, m.message_id, f"/instructions {rest}".strip()[:500]
        )
        if done:
            return
        try:
            self._handle(uid, chat_id, m.chat.type, thread_id, cid, rest.strip())
        except IN.InstructionError as e:
            self._say(chat_id, thread_id, cid, f"Not done: {e}.")
        await self.gw.flush_outbox()

    def _handle(self, uid, chat_id, chat_type, thread_id, cid, rest: str) -> None:
        who = self._who(uid)
        if who is None or chat_type != "private" or chat_id != uid:
            self._say(chat_id, thread_id, cid, "Standing instructions are managed in your private chat.")
            return
        person, scope = who
        words = rest.split(maxsplit=2)
        verb = words[0].lower() if words else ""
        num = words[1].lstrip("#") if len(words) >= 2 else ""
        if verb in ("", "list", "show"):
            text, markup = IN.list_text(self.db, person, scope)
            self._say(chat_id, thread_id, cid, text, markup)
        elif verb == "history" and num.isdigit():
            self._say(chat_id, thread_id, cid, IN.history_text(IN.history(self.db, person, scope, int(num))))
        elif verb in _MOVES and num.isdigit() and len(words) == 2:
            d = IN.change_state(self.db, person, scope, int(num), _MOVES[verb], f"telegram:{uid}")
            self._say(chat_id, thread_id, cid, d.text, d.markup)
        elif verb == "edit" and num.isdigit() and len(words) == 3:
            self._propose(person, scope, uid, chat_id, thread_id, cid, None, words[2], replaces=int(num))
        elif verb == "add" and len(words) >= 2:
            body = rest.split(maxsplit=1)[1]
            first, _, tail = body.partition(" ")
            domain = first.lower().rstrip(":")
            if domain in IN.DOMAINS and tail.strip():
                text = tail
            else:
                domain, text = "general", body
            self._propose(person, scope, uid, chat_id, thread_id, cid, domain, text)
        else:
            self._say(chat_id, thread_id, cid, USAGE)

    def _propose(self, person, scope, uid, chat_id, thread_id, cid, domain, text, replaces=None) -> None:
        iid, note = IN.propose(
            self.db,
            person,
            scope,
            domain=domain,
            text=text,
            source="command",
            created_by=f"telegram:{uid}",
            replaces=replaces,
        )
        if note != "proposed":
            self._say(chat_id, thread_id, cid, f"Instruction #{iid} is already waiting for your tap.")
            return
        IN.post_card(self.db, IN.get(self.db, iid), chat_id, thread_id, cid)

    # ---- buttons ----------------------------------------------------------------------------------

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return IN.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        chat = msg.chat if msg is not None else None
        parsed = IN.parse_callback(q.data)
        if parsed is None or chat is None:
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        kind, ident, h = parsed
        db = self.db
        if kind in ("a", "n"):
            d = IN.decide(db, ident, kind == "a", uid, chat.id, chat.type, h)
        elif kind == "u":
            d = IN.undo(db, ident, uid, chat.id, chat.type, h)
        elif kind in _TAP_MOVES:
            d = IN.tap_state(db, ident, _TAP_MOVES[kind], uid, chat.id, chat.type, h)
        else:  # e (Edit) and h (History) change nothing, but are checked the same way
            row = IN.get(db, ident)
            bad = IN._check_tap(
                db, row, f"instruction.{'edit' if kind == 'e' else 'history'}", uid, chat.id, chat.type, h
            )
            if bad is not None:
                d = bad
            elif kind == "e":
                target = row["instruction_id"]
                d = IN.Decision(
                    f"Send the new wording as: /instructions edit {target} <new text>", True, target
                )
            else:
                chain = IN.history(db, row["person"], row["scope"], int(row["instruction_id"]))
                d = IN.Decision(IN.history_text(chain), True, int(row["instruction_id"]))
        await self.gw.bot.answer_callback_query(q.id, text=d.text[:190])
        if d.ok:
            thread_id = getattr(msg, "message_thread_id", None)
            topic = self.gw.service.topic_for(chat.id, thread_id)
            cid = db.conversation_for(chat.id, thread_id, topic.key, topic.name, topic.target)[
                "conversation_id"
            ]
            self._say(chat.id, thread_id, cid, d.text, d.markup)
            if kind in ("a", "n"):
                try:  # the card loses its buttons and says what happened (cosmetic)
                    row = IN.get(db, ident)
                    await self.gw.edit_formatted(
                        chat.id,
                        msg.message_id,
                        pilot_says(
                            IN.card_text(db, row) + f"\n\n{'Approved' if kind == 'a' else 'Not added'}."
                        ),
                    )
                except Exception:  # noqa: BLE001
                    log.info("instruction card %s not edited", ident)
        await self.gw.flush_outbox()
