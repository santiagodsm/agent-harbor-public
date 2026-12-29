"""`/memory` and the memory buttons (task 0078 A1; the design notes, 2.3 e).

Plain code, no model (CLAUDE.md Rule 1). Every change goes through the engine desk
(`EngineDesk.call`, origin 'command'), so it is the same operation, audit row and [Undo] as when
The owner says it in words.

- `/memory`: counts by kind and the 10 most used items, each with [Forget] [Edit].
- `/memory <words>`: search; each line with [Forget] [Edit].
- `/memory pending`: items waiting for him (facts from others, backfill candidates) with
  [Accept] [Reject].
- `/memory edit <n> <new line>`: correct one item (the old one is kept as history).
- `/memory forget <words>`: forget everything about <words>, after ONE confirm button (design 2.4:
  the only "are you sure").
- Buttons `mem:f|e|a|r:<id>:<hash>` (forget, edit, accept, reject one item), `mem:x:<hash>:<ids>`
  (confirm forget-all), `mem:k` (keep), `mem:b:...` (the backfill card, awareness/memory_backfill).
  Only the person's own Telegram user in his private chat; the hash binds the button to the item.
"""

from __future__ import annotations

import hashlib
import json
import logging

from telegram import InlineKeyboardMarkup

from agent_harbor import profile as PF
from agent_harbor.agents import pilot_says
from agent_harbor.awareness import memory as MEM
from agent_harbor.awareness import memory_backfill as MB
from agent_harbor.engine import act

log = logging.getLogger("agent_harbor.gateway.memory")

COMMANDS = ("memory",)
CB = "mem:"
TOP = 10
MAX_PENDING_SHOWN = 15
USAGE = (
    "Usage: /memory, /memory <words>, /memory pending, /memory edit <n> <new line>, "
    "/memory forget <words> (everything about it, after one confirm)."
)


def _h(person: str, scope: str, d) -> str:
    body = f"{person}|{scope}|{int(d['memory_id'])}|{d['created_at']}"
    return hashlib.sha256(body.encode()).hexdigest()[:8]


def _ids_h(person: str, scope: str, uid, ids: list[int]) -> str:
    body = f"{person}|{scope}|{uid}|" + ",".join(str(i) for i in sorted(ids))
    return hashlib.sha256(body.encode()).hexdigest()[:10]


def _b36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        n, r = divmod(int(n), 36)
        out = digits[r] + out
        if n == 0:
            return out


def _btn(text: str, data: str) -> dict:
    return {"text": text[:40], "callback_data": data[:64]}


def item_rows(person: str, scope: str, items: list[dict], pending: bool = False) -> list[list[dict]]:
    rows = []
    for d in items:
        i, h = int(d["memory_id"]), _h(person, scope, d)
        if pending:
            rows.append([_btn(f"Accept {i}", f"{CB}a:{i}:{h}"), _btn(f"Reject {i}", f"{CB}r:{i}:{h}")])
        else:
            rows.append([_btn(f"Forget {i}", f"{CB}f:{i}:{h}"), _btn(f"Edit {i}", f"{CB}e:{i}:{h}")])
    return rows


def _short(d: dict) -> str:
    tag = " (learned)" if d.get("trust") in ("observed", "inferred") else ""
    return f"{d['memory_id']}. [{d['kind']}] {d['subject']}: {d['text']}{tag}"


class MemoryDesk:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def db(self):
        return self.gw.service.db

    @property
    def desk(self) -> act.EngineDesk:
        return self.gw.service.engine_desk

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

    def _ctx(self, person: str, scope: str, cid) -> act.CallContext:
        return act.CallContext(act.DEFAULT_CALLER, scope, person, person, "command", None, cid)

    # ---- the command ------------------------------------------------------------------------------

    async def on_command(self, update, rest: str) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        uid = m.from_user.id if m.from_user else None
        cid, done = self.gw._record_command(chat_id, thread_id, m.message_id, f"/memory {rest}".strip()[:500])
        if done:
            return
        who = self._who(uid, chat_id, m.chat.type)
        if who is None:
            self._say(chat_id, thread_id, cid, "No memory for you here.")
        else:
            self.handle(who[0], who[1], uid, chat_id, thread_id, cid, rest.strip(), update.update_id)
        await self.gw.flush_outbox()

    def handle(self, person, scope, uid, chat_id, thread_id, cid, rest: str, update_id=None) -> None:
        words = rest.split(maxsplit=2)
        verb = words[0].lower() if words else ""
        if not verb:
            self._overview(person, scope, chat_id, thread_id, cid)
        elif verb == "pending" and len(words) == 1:
            self.post_pending(person, scope, chat_id, thread_id, cid)
        elif verb == "edit":
            if len(words) < 3 or not words[1].isdigit():
                self._say(chat_id, thread_id, cid, "Usage: /memory edit <n> <new line>")
                return
            res = self.desk.call(
                self._ctx(person, scope, cid),
                "memory_update",
                {"id": int(words[1]), "text": words[2], "reason": "/memory edit"},
                request_id=f"tg:{update_id}" if update_id is not None else None,
            )
            self._say(chat_id, thread_id, cid, res.text, res.markup())
        elif verb == "forget" and len(words) >= 2:
            self._ask_forget_all(person, scope, uid, chat_id, thread_id, cid, rest.split(maxsplit=1)[1])
        elif verb in ("help", "?"):
            self._say(chat_id, thread_id, cid, USAGE)
        else:
            self._search(person, scope, chat_id, thread_id, cid, rest)

    def _overview(self, person, scope, chat_id, thread_id, cid) -> None:
        n = MEM.counts(self.db, person, scope)
        pend = len(MEM.list_items(self.db, person, scope, status="pending", limit=200))
        if not n and not pend:
            self._say(chat_id, thread_id, cid, 'Nothing remembered yet. Say "remember that ...".')
            return
        total = sum(n.values())
        lines = [
            f"I remember {total} thing{'s' if total != 1 else ''}: "
            + ", ".join(f"{k} {v}" for k, v in sorted(n.items()))
            + "."
        ]
        if pend:
            lines.append(f"{pend} waiting for you: /memory pending.")
        top = MEM.list_items(self.db, person, scope, limit=TOP, order="used")
        if top:
            lines.append("\nMost used:")
            lines += [_short(d) for d in top]
        lines.append("\n/memory <words> searches.")
        markup = {"inline_keyboard": item_rows(person, scope, top)} if top else None
        self._say(chat_id, thread_id, cid, "\n".join(lines), markup)

    def _search(self, person, scope, chat_id, thread_id, cid, query: str) -> None:
        found = MEM.search(self.db, person, scope, query, limit=TOP)
        if not found:
            self._say(chat_id, thread_id, cid, "Nothing remembered matches that.")
            return
        self._say(
            chat_id,
            thread_id,
            cid,
            "\n".join(_short(d) for d in found),
            {"inline_keyboard": item_rows(person, scope, found)},
        )

    def post_pending(self, person, scope, chat_id, thread_id, cid) -> int:
        items = MEM.list_items(self.db, person, scope, status="pending", limit=200)
        if not items:
            self._say(chat_id, thread_id, cid, "Nothing waiting for you.")
            return 0
        shown = items[:MAX_PENDING_SHOWN]
        lines = ["Waiting for you (Accept = I use it; Reject = I forget it):"]
        lines += [_short(d) for d in shown]
        if len(items) > len(shown):
            lines.append(f"... and {len(items) - len(shown)} more after these.")
        self._say(
            chat_id,
            thread_id,
            cid,
            "\n".join(lines),
            {"inline_keyboard": item_rows(person, scope, shown, True)},
        )
        return len(shown)

    def _ask_forget_all(self, person, scope, uid, chat_id, thread_id, cid, what: str) -> None:
        items = MEM.about(self.db, person, scope, what)
        if not items:
            self._say(chat_id, thread_id, cid, f"Nothing remembered about {what[:80]!r}.")
            return
        ids = sorted(int(d["memory_id"]) for d in items)
        enc = ".".join(_b36(i) for i in ids)
        data = f"{CB}x:{_ids_h(person, scope, uid, ids)}:{enc}"
        if len(data) > 64:
            self._say(
                chat_id,
                thread_id,
                cid,
                f"{len(ids)} items about {what[:80]!r}; too many for one button. Forget a few at a time.",
            )
            return
        lines = [f"Forget everything about {what[:80]!r}? These {len(ids)} go:"]
        lines += [_short(d) for d in items[:15]]
        markup = {"inline_keyboard": [[_btn(f"Forget {len(ids)}", data), _btn("Keep", f"{CB}k")]]}
        self._say(chat_id, thread_id, cid, "\n".join(lines), markup)

    # ---- buttons ----------------------------------------------------------------------------------

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return bool(data) and str(data).startswith(CB)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        chat = msg.chat if msg is not None else None
        thread_id = getattr(msg, "message_thread_id", None) if msg is not None else None
        self._forgotten: list[int] = []
        note = self.tap(uid, chat.id if chat else None, chat.type if chat else None, thread_id, q.data)
        await self.gw.bot.answer_callback_query(q.id, text=note[:190])
        await self._edit_forgotten()
        await self.gw.flush_outbox()

    async def _edit_forgotten(self) -> None:
        """Task 0091 I1: a forget also edits the sent messages that carried those words (the
        "Remembered: ..." line, a /memory list) to their blanked text. Never raises."""
        edits, self._forgotten = list(getattr(self, "_forgotten", []) or []), []
        for oid in edits:
            o = self.db.one(
                "SELECT chat_id, telegram_message_id, text, reply_markup FROM outbound_message WHERE id=?",
                (oid,),
            )
            if o is None or o["telegram_message_id"] is None:
                continue
            try:  # review round 1 (finding 8): the message's own buttons stay
                raw = json.loads(o["reply_markup"]) if o["reply_markup"] else None
                markup = InlineKeyboardMarkup.de_json(raw, self.gw.bot) if raw else None
            except (ValueError, TypeError, KeyError):
                markup = None
            try:  # the stored text is already blanked by memory.forget
                await self.gw.edit_formatted(
                    o["chat_id"], o["telegram_message_id"], o["text"], reply_markup=markup
                )
            except Exception as e:  # noqa: BLE001 - too old to edit, already edited, Telegram down
                log.info("memory: message %s not edited: %s", o["telegram_message_id"], type(e).__name__)

    def _note_forgotten(self, res, before: list[int]) -> None:
        if res.status == "ok" and before:
            self._forgotten = [*getattr(self, "_forgotten", []), *before]

    def _cid(self, chat_id, thread_id):
        topic = self.gw.service.topic_for(chat_id, thread_id)
        return self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)[
            "conversation_id"
        ]

    def _refused(self, uid, reason: str) -> None:
        self.db.audit(f"telegram:{uid}", "memory.button", "refused", metadata={"reason": reason})

    def tap(self, uid, chat_id, chat_type, thread_id, data: str) -> str:
        """One button. Returns the short note for the tap; lines go to the outbox."""
        data = str(data or "")
        if MB.is_callback(data):
            note, ok, action = MB.decide(self.db, uid, chat_id, chat_type, data)
            if ok:
                cid = self._cid(chat_id, thread_id)
                who = self._who(uid, chat_id, chat_type)
                if action == "review" and who:
                    self.post_pending(who[0], who[1], chat_id, thread_id, cid)
                else:
                    self._say(chat_id, thread_id, cid, note)
            return note
        who = self._who(uid, chat_id, chat_type)
        if who is None:
            self.db.audit(
                f"telegram:{uid}", "memory.button", "refused", metadata={"reason": "user not allowed"}
            )
            return "Not allowed."
        person, scope = who
        body = data[len(CB) :]
        if body == "k":
            return "Kept."
        kind, _, rest = body.partition(":")
        cid = self._cid(chat_id, thread_id)
        ctx = self._ctx(person, scope, cid)
        if kind == "x":
            h, _, enc = rest.partition(":")
            try:
                ids = sorted(int(x, 36) for x in enc.split(".") if x)
            except ValueError:
                return "Unknown button."
            if not ids or _ids_h(person, scope, uid, ids) != h:
                self.db.audit(
                    f"telegram:{uid}", "memory.button", "refused", metadata={"reason": "hash mismatch"}
                )
                return "This button does not match; nothing done."
            # no request id: a second tap finds nothing left to forget (the state is the guard)
            before = MEM.confirmation_messages(self.db, person, scope, ids)
            res = self.desk.call(ctx, "memory_forget", {"ids": ids, "reason": "/memory forget"})
            self._note_forgotten(res, before)
            self._say(chat_id, thread_id, cid, res.text, res.markup())
            return res.text
        num, _, h = rest.partition(":")
        if kind not in ("f", "e", "a", "r") or not num.isdigit():
            return "Unknown button."
        r = MEM._row(self.db, person, scope, int(num))
        if r is None or _h(person, scope, r) != h:
            self._refused(uid, "hash mismatch")
            return "This button does not match an item; nothing done."
        mid = int(num)
        if r["status"] not in ("active", "pending"):
            return f"Memory {mid} is {r['status']}."
        if kind == "e":
            self._say(
                chat_id, thread_id, cid, f"To change memory {mid}, send: /memory edit {mid} <the new line>"
            )
            return "Send the new line."
        op = {"f": "memory_forget", "r": "memory_forget", "a": "memory_confirm"}[kind]
        before = MEM.confirmation_messages(self.db, person, scope, [mid]) if op == "memory_forget" else []
        res = self.desk.call(ctx, op, {"id": mid})  # a second tap: the item's status refuses it
        self._note_forgotten(res, before)
        self._say(chat_id, thread_id, cid, res.text, res.markup())
        return res.text
