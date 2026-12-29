"""Card replies bind to the card's subject (task 0132 WP3; the design notes, T6).

Why: a short "Pagado" typed after a card could close the wrong matter when a chat model guesses which
one was meant. Rules
here, first handler after commands (switch `card_binding`, missing = on):

1. A Telegram reply to one of our messages that has a subject (outbound_message.subject_kind/id,
   migration 0053) binds to that subject. A reply to one of our messages WITHOUT a subject never
   binds (he pointed at something else): normal routing.
2. Else, a short message (<= 6 words) made only of status words (pagado, hecho, listo, done,
   paid, snooze, más tarde, cancela, no aplica ... plus fillers like "ya", "todo", "gracias"; a bare
   "ya" is not one) binds to the one card with a subject posted in this topic in the last 30
   minutes, and only while that card is still the newest message Harbor posted in the topic
   (integration 0138). A word that names
   something ("Seguros Uno también está pagado") is not a status-only message: normal routing (the chat
   model then needs the matter's number to close it: ops.MatterClose).
3. Two or more such cards: one button per card plus "None of these". Never a guess.
4. No candidate: normal routing.

What a bound message does (matters; other subjects fall through to their own desks):
- the matter is done/dropped: "That one was already closed ... Reopen it?" [Reopen] [No]; it is
  never redirected to another matter;
- done words (pagado, done ...): Matters.done with the explicit id, no model; the reply carries
  [Undo];
- snooze words: the card's snooze (09:00 the next morning);
- anything else (a reply with words, "cancela", "no aplica"): a chat turn with that matter's
  preamble (matters_topic.matter_preamble), so the model knows exactly which matter it is about.

Callbacks use the prefix "cb" and are routed through the Matters desk (matters_topic.on_callback),
so telegram_gateway.py needs only the one on_message line (WP5 owns that file).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import timedelta

from agent_harbor.awareness import switches as SW
from agent_harbor.coordinator.service import pilot_says
from agent_harbor.db.repository import iso, parse_iso
from agent_harbor.engine import matters as M

log = logging.getLogger("agent_harbor.gateway.card_binding")

SWITCH = "card_binding"
RECENT_S = 30 * 60
MAX_WORDS = 6
CB_PICK = "cbp:"  # cbp:<kind initial><id>:<message row id>   one candidate chosen
CB_NONE = "cbn:"  # cbn:<message row id>                        none of these: normal chat
CB_REOPEN = "cbr:"  # cbr:<matter id>:y|n                        reopen a closed matter or not
PREFIXES = (CB_PICK, CB_NONE, CB_REOPEN)
KIND_CODE = {"matter": "m", "incident": "i", "signal": "s", "school": "k"}
CODE_KIND = {v: k for k, v in KIND_CODE.items()}

# status vocabulary (normalized: lower case, no accents). Phrases first.
DONE_WORDS = (
    "ya esta pagado",
    "ya pague",
    "ya quedo",
    "pagado",
    "pagada",
    "pague",
    "hecho",
    "hecha",
    "listo",
    "lista",
    "resuelto",
    "terminado",
    "done",
    "paid",
    "finished",
    "completed",
    "complete",
)  # integration 0138: a bare "ya" is not a done word ("ya" = "already/now"; "ya pagado" still is)
SNOOZE_WORDS = ("mas tarde", "snooze", "luego", "despues", "later", "manana", "tomorrow")
OTHER_WORDS = ("no aplica", "cancela", "cancelar", "cancel", "olvidalo", "n/a")
FILLERS = frozenset(
    "ya esta todo tambien it is its all ok okay si yes gracias thanks thank you eso that this por favor "
    "please already the de la el lo".split()
)


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9/]+", s))


def status_action(text: str) -> str | None:
    """'done' | 'snooze' | 'other' when the message is ONLY status words (and fillers), <= 6 words;
    None otherwise (it says something more: normal routing)."""
    s = _norm(text)
    if not s or len(s.split()) > MAX_WORDS:
        return None
    found = None
    for action, words in (("other", OTHER_WORDS), ("snooze", SNOOZE_WORDS), ("done", DONE_WORDS)):
        for w in words:
            if re.search(rf"(?:^| ){re.escape(w)}(?: |$)", s):
                s = re.sub(rf"(?:^| ){re.escape(w)}(?= |$)", " ", s).strip()
                found = found or action
    if found is None:
        return None
    if any(w not in FILLERS for w in s.split()):
        return None
    return found


@dataclass
class Candidate:
    kind: str
    id: str
    outbound_id: int

    @property
    def code(self) -> str:
        return f"{KIND_CODE.get(self.kind, 'x')}{self.id}"


@dataclass
class Binding:
    """result: 'bound' (one subject), 'choose' (2+), 'none' (normal routing)."""

    result: str
    action: str | None = None  # done | snooze | other | None (a reply with words)
    candidates: list[Candidate] = field(default_factory=list)
    via: str = ""  # reply | recent


def resolve(db, chat_id: int, thread_id: int | None, text: str, reply_to: int | None, now) -> Binding:
    """The pure-ish rule (DB reads only). `reply_to`: the Telegram id this message replies to
    (None, or the topic root, = not a reply)."""
    action = status_action(text)
    if reply_to is not None:
        row = db.one(
            "SELECT id, subject_kind, subject_id FROM outbound_message"
            " WHERE chat_id=? AND telegram_message_id=?"
            " ORDER BY id DESC LIMIT 1",
            (chat_id, reply_to),
        )
        if row is not None and row["subject_kind"]:
            return Binding(
                "bound", action, [Candidate(row["subject_kind"], row["subject_id"], row["id"])], "reply"
            )
        return Binding("none", action)
    if action is None:
        return Binding("none")
    # integration 0138: a bare message binds only while the card is still the newest thing Harbor
    # posted in this topic (anything posted after it, he may be answering that instead)
    newest = db.one(
        "SELECT id, subject_kind FROM outbound_message WHERE chat_id=? AND COALESCE(message_thread_id, 0)=?"
        " AND kind IS NOT 'voice' ORDER BY id DESC LIMIT 1",
        (chat_id, int(thread_id or 0)),
    )
    if newest is None or not newest["subject_kind"]:
        return Binding("none", action)
    since = iso(now - timedelta(seconds=RECENT_S))
    rows = db.query(
        "SELECT id, subject_kind, subject_id FROM outbound_message WHERE chat_id=?"
        " AND COALESCE(message_thread_id, 0)=? AND subject_kind IS NOT NULL"
        " AND COALESCE(sent_at, created_at) >= ? ORDER BY id DESC",
        (chat_id, int(thread_id or 0), since),
    )
    seen: dict[tuple[str, str], Candidate] = {}
    for r in rows:
        seen.setdefault(
            (r["subject_kind"], r["subject_id"]), Candidate(r["subject_kind"], r["subject_id"], r["id"])
        )
    cands = list(seen.values())
    if not cands:
        return Binding("none", action)
    if len(cands) == 1:
        return Binding("bound", action, cands, "recent")
    return Binding("choose", action, cands[:6], "recent")


def is_callback(data: str | None) -> bool:
    return bool(data) and data.startswith(PREFIXES)


class CardDesk:
    """Owned by the Matters desk (gw.matters.cards). One call line in telegram_gateway._on_message."""

    def __init__(self, matters_desk):
        self.md = matters_desk

    @property
    def gw(self):
        return self.md.gw

    @property
    def db(self):
        return self.md.db

    @property
    def service(self):
        return self.md.service

    @property
    def store(self) -> M.Matters:
        return self.md.store

    # ---- messages ----------------------------------------------------------------------------

    async def on_message(self, update) -> bool:
        """True when this message was handled here (bound or buttons posted)."""
        if not SW.enabled(SWITCH):
            return False
        m = update.message
        if m is None or not m.text or m.chat.type != "private":
            return False
        chat_id, thread_id, text = m.chat.id, m.message_thread_id, m.text.strip()
        r = m.reply_to_message
        # inside a topic every message "replies" to the topic's root; only a real reply counts
        reply_to = r.message_id if r is not None and r.message_id != thread_id else None
        b = resolve(self.db, chat_id, thread_id, text, reply_to, self.db.clock())
        if b.result == "none":
            return False
        if b.result == "choose":
            cid, mrow = self._record_in(chat_id, thread_id, m.message_id, text, reply_to)
            if mrow is None:
                return True  # replayed update: answered the first time
            rows = [[self._label_button(c, mrow)] for c in b.candidates]
            rows.append([{"text": "None of these", "callback_data": f"{CB_NONE}{mrow}"}])
            self.db.enqueue_outbound(
                chat_id,
                thread_id,
                pilot_says("Which one do you mean?"),
                cid,
                None,
                "card_binding",
                reply_markup={"inline_keyboard": rows},
            )
            self.db.audit(
                f"telegram:{m.from_user.id}",
                "card.bind",
                "choose",
                metadata={"candidates": [c.code for c in b.candidates]},
            )
            await self.gw.flush_outbox()
            return True
        c = b.candidates[0]
        if c.kind != "matter":
            return False  # incidents, signals, school: their own desks (attention, incidents ...)
        return await self._act(update, int(c.id), b.action, reply_to, b.via)

    async def _act(self, update, mid: int, action: str | None, reply_to: int | None, via: str) -> bool:
        m = update.message
        chat_id, thread_id, text = m.chat.id, m.message_thread_id, m.text.strip()
        actor = f"telegram:{int(m.from_user.id)}"
        matter = self.store.get(mid)
        if matter is None:
            return False
        self.db.audit(
            actor, "card.bind", "bound", entity=f"matter:{mid}", metadata={"via": via, "action": action}
        )
        if matter["state"] in M.CLOSED or action in ("done", "snooze"):
            cid, mrow = self._record_in(chat_id, thread_id, m.message_id, text, reply_to)
            if mrow is None:
                return True
            reply, markup = self._apply(mid, action, actor)
            self.db.enqueue_outbound(
                chat_id, thread_id, pilot_says(reply), cid, None, f"matter:{mid}", reply_markup=markup
            )
            await self.gw.flush_outbox()
            return True
        # words about it: a chat turn that knows exactly which matter (no guessing by the model)
        from agent_harbor.gateway.matters_topic import matter_preamble

        pre = matter_preamble(self.store, matter, self.md.tz)
        tid = self.service.submit_chat(chat_id, thread_id, text, update.update_id, m.message_id, preamble=pre)
        self._mark_reply(chat_id, thread_id, m.message_id, reply_to)
        if tid is not None:
            await self.gw._typing(chat_id, thread_id, tid)
        return True

    def _apply(self, mid: int, action: str | None, actor: str) -> tuple[str, dict | None]:
        """(reply text, markup) for a bound status word on matter `mid`. Never another matter."""
        from agent_harbor.gateway import matters_topic as MT

        m = self.store.get(mid)
        if m["state"] in M.CLOSED:
            state = "done" if m["state"] == "done" else "dropped"
            return (
                f"That one was already closed: matter {mid}, {m['title']} ({state}). Reopen it?",
                {
                    "inline_keyboard": [
                        [
                            {"text": "Reopen", "callback_data": f"{CB_REOPEN}{mid}:y"},
                            {"text": "No", "callback_data": f"{CB_REOPEN}{mid}:n"},
                        ]
                    ]
                },
            )
        if action == "done":
            ch = self.store.done(mid, actor=actor, origin="owner")
            if ch is None:
                return f"Matter {mid} had nothing to change.", None
            return f"Closed matter {mid} as done: {m['title']}.", MT.undo_markup(ch)
        now = self.db.clock()
        after = parse_iso(m["next_action_at"]) if m["next_action_at"] else None
        ch = self.store.snooze(mid, MT.next_morning(now, self.md.tz, after), actor=actor, origin="owner")
        if ch is None:
            return f"Matter {mid} had nothing to change.", None
        return f"{ch.text}.", MT.undo_markup(ch)

    def _label_button(self, c: Candidate, mrow: int) -> dict:
        label = f"{c.kind.capitalize()} {c.id}"
        if c.kind == "matter":
            row = self.store.get(int(c.id))
            if row is not None:
                label = f"Matter: {row['title']}"
        return {"text": label[:60], "callback_data": f"{CB_PICK}{c.code}:{mrow}"}

    def _record_in(self, chat_id, thread_id, telegram_id, text, reply_to) -> tuple[int, int | None]:
        """(conversation id, message row id); row None when this update was recorded before."""
        topic = self.service.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        cid = int(conv["conversation_id"])
        with self.db.tx() as c:
            if self.db.inbound_message_exists(cid, telegram_id):
                return cid, None
            mrow = self.db.add_message(cid, "in", "user", text, telegram_message_id=telegram_id)
            if reply_to is not None:
                c.execute("UPDATE message SET reply_to_telegram_id=? WHERE message_id=?", (reply_to, mrow))
        return cid, mrow

    def _mark_reply(self, chat_id, thread_id, telegram_id, reply_to) -> None:
        if reply_to is None:
            return
        topic = self.service.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        with self.db.tx() as c:
            c.execute(
                "UPDATE message SET reply_to_telegram_id=? WHERE conversation_id=? AND telegram_message_id=?"
                " AND direction='in'",
                (reply_to, conv["conversation_id"], telegram_id),
            )

    # ---- buttons (routed through MattersDesk.on_callback, which already checked the user) ------

    async def on_callback(self, q, actor: str) -> str:
        data = q.data or ""
        if data.startswith(CB_REOPEN):
            num, _, yn = data[len(CB_REOPEN) :].partition(":")
            if not num.isdigit():
                return "Unknown matter."
            mid = int(num)
            if yn != "y":
                return "OK, left closed."
            from agent_harbor.gateway import matters_topic as MT

            ch = self.store.reopen(
                mid,
                actor=actor,
                origin="owner",
                next_action_at=MT.next_morning(self.db.clock(), self.md.tz),
            )
            if ch is None:
                return "No change."
            # 3.6: reopening does not bring the cancelled reminders back; ask instead of guessing
            m = q.message
            if m is not None:
                self.db.enqueue_outbound(
                    m.chat.id,
                    m.message_thread_id,
                    pilot_says(
                        f"Reopened matter {mid}. Its old reminders stay cancelled: set the reminders again?"
                    ),
                    None,
                    None,
                    f"matter:{mid}",
                )
            return f"{ch.text}."
        if data.startswith(CB_NONE):
            raw = data[len(CB_NONE) :]
            row = (
                self.db.one("SELECT * FROM message WHERE message_id=?", (int(raw),))
                if raw.isdigit()
                else None
            )
            if row is None:
                return "That message is gone."
            conv = self.db.conversation(row["conversation_id"])
            tid = self._chat_from_row(row, conv, None)
            return "OK, sent it on as a normal message." if tid else "Already sent on."
        # CB_PICK
        code, _, raw = data[len(CB_PICK) :].partition(":")
        kind = CODE_KIND.get(code[:1])
        sid = code[1:]
        row = self.db.one("SELECT * FROM message WHERE message_id=?", (int(raw),)) if raw.isdigit() else None
        if kind is None or not sid.isdigit() or row is None:
            return "Unknown choice."
        if kind != "matter":
            conv = self.db.conversation(row["conversation_id"])
            self._chat_from_row(row, conv, None)
            return "Sent it on."
        mid = int(sid)
        if self.store.get(mid) is None:
            return "Unknown matter."
        action = status_action(row["text"])
        conv = self.db.conversation(row["conversation_id"])
        if action in ("done", "snooze") or self.store.get(mid)["state"] in M.CLOSED:
            reply, markup = self._apply(mid, action, actor)
            self.db.enqueue_outbound(
                conv["chat_id"],
                conv["message_thread_id"] or None,
                pilot_says(reply),
                conv["conversation_id"],
                None,
                f"matter:{mid}",
                reply_markup=markup,
            )
            return reply[:180]
        from agent_harbor.gateway.matters_topic import matter_preamble

        self._chat_from_row(row, conv, matter_preamble(self.store, self.store.get(mid), self.md.tz))
        return f"Matter {mid}: passed to Shelly."

    def _chat_from_row(self, row, conv, preamble: str | None) -> int | None:
        """A chat task for an inbound message already recorded here (buttons): the stored message is
        not recorded again (service.submit_chat would refuse it as already there)."""
        topic = self.service.topic_for(conv["chat_id"], conv["message_thread_id"] or None)
        body = f"{preamble}\n\n{row['text']}" if preamble else row["text"]
        with self.db.tx():
            if row["task_id"] is not None:
                return None
            tid = self.service._create(
                conv["chat_id"],
                conv["message_thread_id"] or None,
                conv,
                topic,
                body,
                None,
                "chat",
                None,
                None,
                row["message_id"],
            )
        return tid
