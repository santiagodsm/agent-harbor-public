"""`/profile` and the profile cards' buttons (task 0070; the design notes).

- `/profile`: the current profile (version number, every section).
- `/profile proposals`: every pending proposed change as its own card with [Approve] [Reject].
- `/profile history`: the last versions and what changed in each.
- `/profile undo`: back to the content before the latest change (as a new version).
- `/profile learn`: where the Sent-mail learning stands (last run, emails read, corrections waiting).
- `/profile forget <words>`: a proposal to remove the one line that matches (card, one tap).
- `/profile add <section> <line>`: a proposal to add a line (card, one tap).
- Buttons `pf:a|r:<proposal>:<hash>` and `pf:u:<version>:<hash>`: only the person's own Telegram
  user in his private chat (re-checked in ProfileStore). A change is applied only by Approve.
- Task 0133 (WP4, switch quiet_system): two or more pending proposals are ONE card with the list and
  [Approve all] [Reject all] [Review one by one] (`pf:b:<A|R|L>:<max id>:<hash10>`, the hash over
  the listed ids and payload hashes: a tap after the list changed does nothing and shows the new
  list). Each change still goes through ProfileStore.decide with its own stored hash.

Plain code, no model (CLAUDE.md Rule 1).
"""

from __future__ import annotations

import json
import logging

from agent_harbor import profile as PF
from agent_harbor import quiet as Q
from agent_harbor.agents import pilot_says

log = logging.getLogger("agent_harbor.gateway.profile")

COMMANDS = ("profile",)
MAX_CARDS = 15  # per /profile proposals or weekly review
USAGE = (
    "Usage: /profile, /profile proposals, /profile history, /profile undo, /profile learn, "
    "/profile forget <words>, /profile add <section> <line>. Sections: " + ", ".join(PF.SECTION_KEYS) + "."
)


def history_text(rows) -> str:
    if not rows:
        return "No profile yet."
    out = ["Profile history (newest first):"]
    for r in rows:
        try:
            ch = json.loads(r["change"] or "{}")
        except ValueError:
            ch = {}
        if r["source"] == "seed":
            what = "first version, from your written instructions"
        elif r["source"] == "undo":
            what = f"undo of version {ch.get('undo_of')} (content of version {ch.get('restores')})"
        else:
            what = str(ch.get("text") or "approved change")[:160]
        out.append(f"v{r['version_id']} {str(r['created_at'])[:10]}: {what}")
    return "\n".join(out)


class ProfileDesk:
    def __init__(self, gateway):
        self.gw = gateway

    @property
    def db(self):
        return self.gw.service.db

    @property
    def store(self) -> PF.ProfileStore:
        return PF.ProfileStore(self.db)

    def _say(self, chat_id, thread_id, cid, text: str, markup=None) -> None:
        self.db.enqueue_outbound(
            chat_id, thread_id, pilot_says(text), cid, None, "coordinator", reply_markup=markup
        )

    def post_cards(
        self, person: str, chat_id: int, thread_id, cid, rows=None, one_by_one: bool = False
    ) -> int:
        rows = self.store.pending(person) if rows is None else rows
        if not one_by_one and len(rows) >= Q.BATCH_MIN and Q.active():
            self.post_batch(rows, chat_id, thread_id, cid)
            return len(rows)
        for r in rows[:MAX_CARDS]:
            self.store.post_card(r, chat_id, thread_id, cid)
        return min(len(rows), MAX_CARDS)

    def post_batch(self, rows, chat_id: int, thread_id, cid) -> int:
        """Task 0133: one card for every pending proposal (never one card per proposal)."""
        with self.db.tx():
            oid = self.db.enqueue_outbound(
                chat_id,
                thread_id,
                pilot_says(Q.profile_batch_text(rows)),
                cid,
                None,
                "profile:batch",
                reply_markup=Q.profile_batch_markup(rows),
            )
            for r in rows:
                self.store.mark_posted(int(r["proposal_id"]))
        return oid

    async def _on_batch(self, q, parsed) -> None:
        verb, top, h = parsed
        msg = q.message
        chat = msg.chat
        uid = q.from_user.id if q.from_user else None
        store = self.store
        person = store.person_for_user(uid)
        if person is None or not store._allowed(person, uid, chat.id, chat.type):
            self.db.audit(f"telegram:{uid}", "profile.batch", "refused", metadata={"verb": verb})
            await self.gw.bot.answer_callback_query(q.id, text="Not allowed.")
            return
        thread_id = getattr(msg, "message_thread_id", None)
        topic = self.gw.service.topic_for(chat.id, thread_id)
        cid = self.db.conversation_for(chat.id, thread_id, topic.key, topic.name, topic.target)[
            "conversation_id"
        ]
        rows = Q.batch_rows(store.pending(person), top)
        if not rows:
            await self.gw.bot.answer_callback_query(q.id, text="Nothing left to decide.")
            return
        if Q.profile_batch_hash(rows) != h:
            # decided one by one meanwhile, or new ones: act on nothing, show the current list
            await self.gw.bot.answer_callback_query(q.id, text="The list changed; here is the current one.")
            self.post_batch(store.pending(person), chat.id, thread_id, cid)
            await self.gw.flush_outbox()
            return
        if verb == "L":
            await self.gw.bot.answer_callback_query(q.id, text="One card each, below.")
            n = self.post_cards(person, chat.id, thread_id, cid, rows, one_by_one=True)
            if len(rows) > n:
                self._say(chat.id, thread_id, cid, f"{len(rows) - n} more after these; decide these first.")
            await self.gw.flush_outbox()
            return
        approve = verb == "A"
        done, failed, last = 0, [], None
        for r in rows:
            d = store.decide(
                int(r["proposal_id"]), approve, uid, chat.id, chat.type, r["payload_sha256"][:12]
            )
            if d.ok:
                done += 1
                last = d
            else:
                failed.append(f"#{r['proposal_id']}: {d.text}")
        self.db.audit(
            f"telegram:{uid}",
            "profile.batch",
            "ok",
            metadata={"verb": verb, "done": done, "failed": len(failed)},
        )
        if approve:
            text = f"Applied {done} profile change{'s' if done != 1 else ''}."
            if last is not None and last.version_id:
                text += f" Profile is now version {last.version_id}; /profile undo reverts the last one."
        else:
            text = f"Rejected {done} proposed change{'s' if done != 1 else ''}. Nothing changed."
        if failed:
            text += "\nNot done:\n" + "\n".join(failed[:10])
        await self.gw.bot.answer_callback_query(q.id, text=text.split("\n")[0][:190])
        self._say(chat.id, thread_id, cid, text)  # one message for the whole batch (no "Applied:" x12)
        try:  # the card loses its buttons (cosmetic)
            await self.gw.edit_formatted(
                chat.id,
                msg.message_id,
                pilot_says(
                    Q.profile_batch_text(rows) + f"\n\n{'Approved' if approve else 'Rejected'} ({done})."
                ),
            )
        except Exception:  # noqa: BLE001
            log.info("profile batch card not edited")
        await self.gw.flush_outbox()

    # ---- the command ------------------------------------------------------------------------------

    async def on_command(self, update, rest: str) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        uid = m.from_user.id if m.from_user else None
        cid, done = self.gw._record_command(
            chat_id, thread_id, m.message_id, f"/profile {rest}".strip()[:500]
        )
        if done:
            return
        try:
            self._handle(uid, m.chat.id, m.chat.type, thread_id, cid, rest.strip(), update.update_id)
        except PF.ProfileError as e:
            self._say(chat_id, thread_id, cid, f"Not done: {e}.")
        await self.gw.flush_outbox()

    def _handle(self, uid, chat_id, chat_type, thread_id, cid, rest: str, update_id) -> None:
        store = self.store
        person = store.person_for_user(uid)
        if person is None or chat_type != "private" or chat_id != uid:
            self._say(chat_id, thread_id, cid, "No profile for you here.")
            return
        words = rest.split(maxsplit=2)
        verb = words[0].lower() if words else ""
        if verb in ("", "show"):
            vid, content = store.content(person)
            if vid is None:
                self._say(chat_id, thread_id, cid, "No profile yet.")
                return
            n = len(store.pending(person))
            tail = f"\n\n{n} proposed change{'s' if n != 1 else ''} waiting: /profile proposals." if n else ""
            self._say(chat_id, thread_id, cid, PF.render_full(content, vid) + tail)
        elif verb == "proposals":
            rows = store.pending(person)
            if not rows:
                self._say(chat_id, thread_id, cid, "No proposed changes.")
                return
            n = self.post_cards(person, chat_id, thread_id, cid, rows)
            if len(rows) > n:
                self._say(chat_id, thread_id, cid, f"{len(rows) - n} more after these; decide these first.")
        elif verb == "history":
            self._say(chat_id, thread_id, cid, history_text(store.history(person)))
        elif verb == "undo":
            d = store.undo(person, uid, chat_id, chat_type)
            self._say(chat_id, thread_id, cid, d.text)
        elif verb == "learn":
            self._say(chat_id, thread_id, cid, self._learn_text(person))
        elif verb == "forget" and len(words) >= 2:
            target = rest.split(maxsplit=1)[1]
            _, content = store.content(person)
            hits = [
                (k, line)
                for k in PF.SECTION_KEYS
                for line in content[k]
                if PF._key(target) and PF._key(target) in PF._key(line)
            ]
            exact = [x for x in hits if PF._key(x[1]) == PF._key(target)]
            hits = exact if len(exact) == 1 else hits  # the exact line wins over partial matches
            if len(hits) != 1:
                self._say(
                    chat_id,
                    thread_id,
                    cid,
                    "No line matches that."
                    if not hits
                    else f"{len(hits)} lines match; use more words from the one to forget (see /profile).",
                )
                return
            self._propose(
                person,
                "remove",
                hits[0][0],
                "",
                hits[0][1],
                uid,
                chat_id,
                thread_id,
                cid,
                "You asked to forget it (/profile forget)",
            )
        elif verb == "add" and len(words) == 3:
            section = words[1].lower()
            self._propose(
                person,
                "add",
                section,
                words[2],
                "",
                uid,
                chat_id,
                thread_id,
                cid,
                "You asked to add it (/profile add)",
            )
        else:
            self._say(chat_id, thread_id, cid, USAGE)

    def _propose(self, person, op, section, text, old, uid, chat_id, thread_id, cid, reason) -> None:
        pid, note = self.store.propose(
            person, op, section, text, old, reason=reason, source="command", created_by=f"telegram:{uid}"
        )
        row = self.store.proposal(pid) if pid is not None else None
        if row is None:
            self._say(chat_id, thread_id, cid, f"Not proposed: {note}.")
            return
        self.store.post_card(row, chat_id, thread_id, cid)

    def _learn_text(self, person: str) -> str:
        st = self.db.one("SELECT * FROM profile_learn_state WHERE person=?", (person,))
        corr = self.db.one(
            "SELECT COUNT(*) AS n FROM profile_correction WHERE person=? AND used_at IS NULL", (person,)
        )["n"]
        job = None
        for r in self.db.query(
            "SELECT job_id, status, next_run_at, config FROM job WHERE kind='run' AND owner=?"
            " AND status IN ('active','paused','failing') ORDER BY job_id",
            (person,),
        ):
            try:
                style = json.loads(r["config"] or "{}").get("source") == "style"
            except ValueError:
                style = False
            if style:
                job = r
                break
        lines = []
        if job is None:
            lines.append("No learning job yet (OPERATIONS 35.6 creates it).")
        else:
            lines.append(
                f"Learning job {job['job_id']}: {job['status']}, next run {str(job['next_run_at'])[:16]} UTC."
            )
        if st is None:
            lines.append(
                "Not run yet: the first run reads the last 12 months of your Sent mail (at most 400)."
            )
        else:
            lines.append(
                f"Last run {str(st['last_run_at'])[:16]} UTC; {st['analysed']} sent emails read so far."
            )
        lines.append(f"Corrections waiting for the next run: {corr}.")
        return "\n".join(lines)

    # ---- buttons ----------------------------------------------------------------------------------

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return PF.is_callback(data)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        chat = msg.chat if msg is not None else None
        batch = Q.parse_profile_batch(q.data)
        if batch is not None and chat is not None:
            await self._on_batch(q, batch)
            return
        parsed = PF.parse_callback(q.data)
        if parsed is None or chat is None:
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        kind, ident, h = parsed
        store = self.store
        if kind in ("a", "r"):
            d = store.decide(ident, kind == "a", uid, chat.id, chat.type, h)
        else:
            person = store.person_for_user(uid) or ""
            d = store.undo(person, uid, chat.id, chat.type, version_id=ident, hprefix=h)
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
                    row = store.proposal(ident)
                    await self.gw.edit_formatted(
                        chat.id,
                        msg.message_id,
                        pilot_says(PF.card_text(row) + f"\n\n{'Approved' if kind == 'a' else 'Rejected'}."),
                    )
                except Exception:  # noqa: BLE001
                    log.info("profile card %s not edited", ident)
        await self.gw.flush_outbox()
