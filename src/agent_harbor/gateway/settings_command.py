"""`/settings` and the settings cards' buttons (task 0081, A4a; the design notes).

- `/settings`: every effective value with its source (default, or changed when and by whom).
- `/settings history`: the last changes, with [Undo] for those that set the current value.
- `/settings set <key> <value>`: a proposal card with [Approve] [No] (his command = his words).
- Buttons `st:a|r:<change>:<hash12>` (decide) and `st:u:<change>:<hash12>` (undo at once, no
  second tap). Only an approver of the change's person, in his private chat (re-checked in
  awareness/settings.py). Nothing is applied without his Approve.

At start the desk binds the settings cache to the coordinator's database for the person of the
authorized user (agents.display, quiet hours: no restart after a change). Plain code, no model
(CLAUDE.md Rule 1).
"""

from __future__ import annotations

import json
import logging

from agent_harbor import profile as PF
from agent_harbor.agents import pilot_says
from agent_harbor.awareness import settings as S

log = logging.getLogger("agent_harbor.gateway.settings")

COMMANDS = ("settings",)
MAX_HISTORY = 10
MAX_UNDO_BUTTONS = 6
USAGE = (
    "Usage: /settings, /settings history, /settings set <key> <value> (a card asks you to approve), "
    "/settings budget [<usd>] (the fast replies' monthly API budget). "
    "Or say it in words, e.g. 'call yourself Luna' or 'quiet hours 23:00-07:00'."
)


BUDGET_KEY = "budget.api_monthly_usd"


def budget_text(db) -> str:
    """Task 0136 (WP7): one plain status of the fast path's API budget."""
    from agent_harbor.usage import budget as B

    try:
        st = B.status(db)
    except Exception:  # noqa: BLE001
        return "The API budget cannot be read right now."
    state = {
        "ok": "fast replies on",
        "warn": "over 80%, fast replies still on",
        "over": "reached: fast replies paused until next month or a higher budget",
    }[st.level]
    return (
        f"API budget {st.month}: ${st.spent_usd:.2f} of ${st.budget_usd:.0f} ({state}); projected "
        f"${st.projected_usd:.0f} by month end. Change it: /settings budget <usd>. Details on the usage page."
    )


def parse_value(text: str):
    """'4' -> 4, 'true' -> True, '["a"]' -> ['a']; anything else stays text ('Sun 17:00')."""
    t = text.strip()
    try:
        v = json.loads(t)
    except ValueError:
        return t
    return v if isinstance(v, (int, bool, list)) and not isinstance(v, float) else t


class SettingsDesk:
    def __init__(self, gateway):
        self.gw = gateway
        try:
            store = PF.ProfileStore(self.db)
            uid = gateway.authorized_user_id
            person = store.person_for_user(uid)
            S.bind(
                self.db,
                person,
                f"personal:{person}" if person else None,
                resolve=lambda: store.person_for_user(uid),
            )
        except Exception:  # noqa: BLE001 - never a start failure: names stay the agents.json ones
            log.exception("settings cache not bound; agents.json names in use")

    @property
    def db(self):
        return self.gw.service.db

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
            chat_id, thread_id, m.message_id, f"/settings {rest}".strip()[:500]
        )
        if done:
            return
        self._handle(uid, chat_id, m.chat.type, thread_id, cid, rest.strip())
        await self.gw.flush_outbox()

    def _handle(self, uid, chat_id, chat_type, thread_id, cid, rest: str) -> None:
        person = PF.ProfileStore(self.db).person_for_user(uid)
        if person is None or chat_type != "private" or chat_id != uid:
            self._say(chat_id, thread_id, cid, "No settings for you here.")
            return
        scope = f"personal:{person}"
        words = rest.split(maxsplit=2)
        verb = words[0].lower() if words else ""
        if verb in ("", "show"):
            lines = S.show_lines(self.db, person, scope)
            self._say(
                chat_id,
                thread_id,
                cid,
                "Settings (value, and whether it is the default or you changed it):\n"
                + "\n".join(lines)
                + "\n\nChange one: /settings set <key> <value>, or say it in words. /settings history.",
            )
        elif verb == "history":
            rows = S.history(self.db, person, scope, MAX_HISTORY)
            if not rows:
                self._say(chat_id, thread_id, cid, "No setting changes yet.")
                return
            buttons = [
                [
                    {
                        "text": f"Undo #{r['change_id']} {r['key']}"[:60],
                        "callback_data": S.callback("u", r["change_id"], r["payload_sha256"]),
                    }
                ]
                for r in rows
                if S.undoable(self.db, r)
            ][:MAX_UNDO_BUTTONS]
            self._say(
                chat_id,
                thread_id,
                cid,
                "Setting changes (newest first):\n" + "\n".join(S.history_line(r) for r in rows),
                {"inline_keyboard": buttons} if buttons else None,
            )
        elif verb == "budget":  # task 0136 (WP7): the fast path's monthly API budget
            if len(words) == 1:
                self._say(chat_id, thread_id, cid, budget_text(self.db))
                return
            rest_words = rest.split()
            if len(rest_words) != 2:
                self._say(
                    chat_id, thread_id, cid, "Usage: /settings budget, or /settings budget <usd> (e.g. 150)."
                )
                return
            words = ["set", BUDGET_KEY, rest_words[1].lstrip("$")]
            self._propose(uid, person, scope, chat_id, thread_id, cid, words)
        elif verb == "set" and len(words) == 3:
            self._propose(uid, person, scope, chat_id, thread_id, cid, words)
        else:
            self._say(chat_id, thread_id, cid, USAGE)

    def _propose(self, uid, person, scope, chat_id, thread_id, cid, words) -> None:
        try:
            row = S.propose(
                self.db,
                person,
                scope,
                words[1],
                parse_value(words[2]),
                requested_by=f"telegram:{uid}",
                origin="command",
            )
        except ValueError as e:
            self._say(chat_id, thread_id, cid, f"Not proposed: {e}.")
            return
        S.post_card(self.db, row, chat_id, thread_id, cid)

    # ---- buttons ----------------------------------------------------------------------------------

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return S.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        chat = msg.chat if msg is not None else None
        parsed = S.parse_callback(q.data)
        if parsed is None or chat is None:
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        kind, ident, h = parsed
        if kind in ("a", "r"):
            d = S.decide(self.db, ident, kind == "a", uid, chat.id, chat.type, h)
        else:
            d = S.undo(self.db, ident, uid, chat.id, chat.type, h)
        await self.gw.bot.answer_callback_query(q.id, text=d.text[:190])
        if d.ok:
            thread_id = getattr(msg, "message_thread_id", None)
            topic = self.gw.service.topic_for(chat.id, thread_id)
            cid = self.db.conversation_for(chat.id, thread_id, topic.key, topic.name, topic.target)[
                "conversation_id"
            ]
            self._say(chat.id, thread_id, cid, d.text, d.markup)
            if kind in ("a", "r"):
                try:  # the card loses its buttons and says what happened (cosmetic)
                    row = S.change(self.db, ident)
                    await self.gw.edit_formatted(
                        chat.id,
                        msg.message_id,
                        pilot_says(
                            S.card_text(self.db, row) + f"\n\n{'Approved' if kind == 'a' else 'Not changed'}."
                        ),
                    )
                except Exception:  # noqa: BLE001
                    log.info("settings card %s not edited", ident)
        await self.gw.flush_outbox()
