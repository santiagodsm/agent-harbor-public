"""`/actions`: the Family Action Tracker in Telegram (task 0115 S4, handoff 2026-10-29 item 5 S4).

Plain code, no model (CLAUDE.md Rule 1). Every read and change goes through the engine desk
(`EngineDesk.call`, origin 'command'), so a command is the same operation and audit row as his
words, scoped to his own personal scope.

- `/actions`: open actions (due first). `/actions all`: also the closed ones.
- `/actions <n>`: one action with its history.
- `/actions <n> done`: his word is the evidence ("confirmed by <person> in Telegram"); refused
  while the action waits for his OK (an approval is not a completion).
- `/actions <n> cancel`: cancel it.
"""

from __future__ import annotations

from agent_harbor import profile as PF
from agent_harbor.agents import pilot_says
from agent_harbor.engine import act

COMMANDS = ("actions",)
USAGE = "Usage: /actions, /actions all, /actions <n>, /actions <n> done, /actions <n> cancel."


class ActionsDesk:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def db(self):
        return self.gw.service.db

    def _say(self, chat_id, thread_id, cid, text: str) -> None:
        self.db.enqueue_outbound(chat_id, thread_id, pilot_says(text), cid, None, "coordinator")

    def _who(self, uid, chat_id, chat_type) -> tuple[str, str] | None:
        """(person, scope) for a known person's own Telegram user in their private chat, else None."""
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
            self._say(chat_id, thread_id, cid, "No actions for you here.")
        else:
            self._say(chat_id, thread_id, cid, self.handle(who[0], who[1], rest.strip(), cid, m.message_id))
        await self.gw.flush_outbox()

    def handle(self, person: str, scope: str, rest: str, cid=None, message_id=None) -> str:
        desk = self.gw.service.engine_desk
        ctx = act.CallContext(act.DEFAULT_CALLER, scope, person, person, "command", None, cid)
        words = rest.lower().split()
        if not words or words == ["open"]:
            return desk.call(ctx, "action_list", {}).text
        if words == ["all"]:
            return desk.call(ctx, "action_list", {"status": "all"}).text
        if not words[0].isdigit() or len(words) > 2:
            return USAGE
        n = int(words[0])
        if len(words) == 1:
            return desk.call(ctx, "action_show", {"id": n}).text
        if words[1] == "cancel":
            return desk.call(ctx, "action_cancel", {"id": n}).text
        if words[1] == "done":
            ev = f"confirmed by {person} in Telegram" + (f" (message {message_id})" if message_id else "")
            return desk.call(ctx, "action_update", {"id": n, "status": "completed", "evidence": ev}).text
        return USAGE
