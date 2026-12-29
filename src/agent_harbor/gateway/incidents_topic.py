"""The Telegram topic "Selfheal" (task 0015): incidents as conversations with Shelly.

The Telegram-specific part only; spool parsing, dedupe, texts and the Pushover fallback live in
agent_harbor.incidents. Nothing here blocks the asyncio loop: the spool, selfheal's log and answer
files and the Pushover call are handled in worker threads.

- One topic "Selfheal", created by the bot once and persisted (topic row `selfheal`, target the
  mini worker). Each new incident is one message there with buttons; repeats edit it.
- Buttons (authorized user only, re-checked here): Details, Ask Shelly to fix, Mute 6 h, Resolve,
  Open thread (a dedicated topic for that incident).
- A reply to an incident message, or any message in an incident's own topic, becomes a chat task
  for Shelly (mini worker) with that incident's context in front of it. A plain message in the
  Selfheal topic goes to Shelly with selfheal context (docs, open incidents, today's log tail).
- selfheal's own repair Claude keeps running independently; Shelly acts only when asked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut

from agent_harbor import incidents
from agent_harbor.coordinator.service import agent_label, pilot_says
from agent_harbor.db.repository import FINAL_TASK_STATES, iso
from agent_harbor.gateway.topic_repair import topic_error

log = logging.getLogger("agent_harbor.gateway.incidents")
SHELLY = "mini-worker"
PRUNE_EVERY_S = 3600


def render(inc) -> tuple[str, dict]:
    return pilot_says(incidents.summary_text(inc)), incidents.buttons(inc)


class IncidentDesk:
    def __init__(self, gateway, pushover_sender=None):
        self.gw = gateway
        self.sender = pushover_sender or incidents.send_pushover
        self._lock = asyncio.Lock()  # one delivery / thread creation at a time
        self._last_prune = 0.0

    @property
    def service(self):
        return self.gw.service

    @property
    def db(self):
        return self.gw.service.db

    @property
    def cfg(self):
        return self.gw.service.cfg

    @property
    def chat_id(self) -> int:
        return int(self.gw.authorized_user_id)  # the private chat's id is the user's id

    # ---- topic -------------------------------------------------------------------------------

    async def ensure_topic(self):
        """The Selfheal topic row, creating the topic once. None when Telegram refuses."""
        row = self.db.topic_by_key(self.chat_id, incidents.TOPIC_KEY)
        if row is not None:
            return row
        try:
            topic = await self.gw.bot.create_forum_topic(chat_id=self.chat_id, name=incidents.TOPIC_NAME)
        except TelegramError as e:
            log.warning("cannot create the Selfheal topic: %s", type(e).__name__)
            self.db.audit(
                "coordinator",
                "telegram.create_topic",
                "error",
                entity=incidents.TOPIC_KEY,
                metadata={"error": str(e)[:200]},
            )
            return None
        thread = topic.message_thread_id
        self.db.save_topic(self.chat_id, incidents.TOPIC_KEY, thread, incidents.TOPIC_NAME, SHELLY)
        self.db.audit(
            "coordinator",
            "telegram.create_topic",
            "ok",
            entity=incidents.TOPIC_KEY,
            metadata={"message_thread_id": thread},
        )
        self.service.reply(
            self.chat_id,
            thread,
            pilot_says(
                "Selfheal: the Mac mini watchdog's alerts land here, one message per incident; repeats "
                f"update it. Reply to an incident to ask {agent_label(SHELLY)} about it, or write here to "
                "ask about selfheal in general. Selfheal keeps fixing things on its own; Shelly only acts "
                "when you ask.",
            ),
            self._conv(thread, incidents.TOPIC_KEY, incidents.TOPIC_NAME),
        )
        return self.db.topic_by_key(self.chat_id, incidents.TOPIC_KEY)

    def _conv(self, thread_id: int, key: str, name: str) -> int:
        return int(self.db.conversation_for(self.chat_id, thread_id, key, name, SHELLY)["conversation_id"])

    def _where(self, inc) -> tuple[int | None, int | None]:
        """(thread, conversation) where messages about this incident go: its own topic if opened."""
        if inc["own_thread_id"] is not None:
            t = inc["own_thread_id"]
            return t, self._conv(t, f"{incidents.THREAD_PREFIX}{inc['incident_id']}", self._thread_title(inc))
        row = self.db.topic_by_key(self.chat_id, incidents.TOPIC_KEY)
        if row is None:
            return None, None
        t = row["message_thread_id"]
        return t, self._conv(t, incidents.TOPIC_KEY, incidents.TOPIC_NAME)

    async def _answer(self, inc) -> str | None:
        """selfheal's repair-Claude answer for this incident, read in a thread."""
        path = incidents.context_of(inc).get("answer_file", "")
        return await asyncio.to_thread(incidents.read_answer_excerpt, path, self.cfg.selfheal_dir)

    @staticmethod
    def _thread_title(inc) -> str:
        return f"Incident #{inc['incident_id']} · {inc['service']}"[:120]

    # ---- delivery ----------------------------------------------------------------------------

    async def deliver(self) -> None:
        """Post new incidents, apply edits and follow-ups, then flush the outbox."""
        async with self._lock:
            pending = self.db.query(
                "SELECT incident_id FROM incident WHERE notify_state != 'none' OR followup IS NOT NULL"
            )
            if not pending:
                return
            # a closed or deleted Selfheal topic is healed by the outbox (gateway.topic_repair,
            # task 0021): the topic row, incidents and pending posts follow the new thread id
            topic = await self.ensure_topic()
            if topic is None:
                return  # Telegram unreachable: the Pushover fallback covers it
            thread = topic["message_thread_id"]
            conv = self._conv(thread, incidents.TOPIC_KEY, incidents.TOPIC_NAME)
            for p in pending:
                with self.db.tx() as c:  # no await inside: the ingest thread waits for this
                    inc = incidents.incident(self.db, p["incident_id"])
                    if inc is None or inc["notify_state"] != "post":
                        continue
                    text, markup = render(inc)
                    oid = self.db.enqueue_outbound(
                        self.chat_id,
                        thread,
                        text,
                        conv,
                        None,
                        f"{incidents.OUT_KIND_PREFIX}{inc['incident_id']}",
                        reply_markup=markup,
                    )
                    c.execute(
                        "UPDATE incident SET chat_id=?, message_thread_id=?, outbound_id=?,"
                        " notify_state='none' WHERE incident_id=?",
                        (self.chat_id, thread, oid, inc["incident_id"]),
                    )
            for p in pending:
                inc = incidents.incident(self.db, p["incident_id"])
                if inc is not None and inc["notify_state"] == "edit":
                    await self._edit(inc)
            for p in pending:
                with self.db.tx() as c:
                    inc = incidents.incident(self.db, p["incident_id"])
                    if inc is None or not inc["followup"]:
                        continue
                    where, wconv = self._where(inc)
                    oid = self.db.enqueue_outbound(
                        self.chat_id,
                        where,
                        pilot_says(f"#{inc['incident_id']} {inc['service']}: {inc['followup']}"),
                        wconv,
                        None,
                        f"{incidents.OUT_KIND_PREFIX}{inc['incident_id']}",
                    )
                    # tracked per message: a critical one Telegram does not deliver gets a Pushover
                    incidents.record_followup(
                        self.db, inc["incident_id"], oid, bool(inc["followup_critical"]), inc["title"]
                    )
                    c.execute(
                        "UPDATE incident SET followup=NULL, followup_critical=0 WHERE incident_id=?",
                        (inc["incident_id"],),
                    )
        await self.gw.flush_outbox()

    async def _edit(self, inc) -> None:
        """Bring the summary message up to date (counter, status, buttons). Cosmetic: a failure is
        logged and the next event tries again."""
        stamp = inc["updated_at"]
        done = True
        text, markup = render(inc)
        o = self.db.one("SELECT * FROM outbound_message WHERE id=?", (inc["outbound_id"],))
        if o is None:
            pass
        elif o["status"] == "pending":  # not sent yet: send the current text instead
            with self.db.tx() as c:
                c.execute(
                    "UPDATE outbound_message SET text=?, reply_markup=? WHERE id=? AND status='pending'",
                    (text, json.dumps(markup, sort_keys=True), o["id"]),
                )
        elif o["status"] == "sending":
            done = False  # being sent right now: edit on the next round
        elif o["status"] == "sent" and o["telegram_message_id"]:
            try:
                await self.gw.edit_formatted(  # Telegram HTML, plain fallback (task 0018)
                    o["chat_id"],
                    o["telegram_message_id"],
                    text,
                    reply_markup=InlineKeyboardMarkup.de_json(markup, self.gw.bot),
                )
            except BadRequest as e:
                err = str(e).lower()
                if "message to edit not found" in err or topic_error(e) is not None:
                    # the summary went with a deleted topic: post it again (the outbox heals the topic)
                    with self.db.tx() as c:
                        c.execute(
                            "UPDATE incident SET notify_state='post', outbound_id=NULL WHERE incident_id=?",
                            (inc["incident_id"],),
                        )
                    return
                if "not modified" not in err:
                    log.warning("incident %s: edit refused: %s", inc["incident_id"], e)
            except (NetworkError, TimedOut):
                done = False
            except TelegramError as e:
                log.warning("incident %s: edit failed: %s", inc["incident_id"], type(e).__name__)
        if done:
            with self.db.tx() as c:  # unless a newer event changed it meanwhile
                c.execute(
                    "UPDATE incident SET notify_state='none' WHERE incident_id=? AND updated_at=?"
                    " AND notify_state='edit'",
                    (inc["incident_id"], stamp),
                )

    # ---- buttons -----------------------------------------------------------------------------

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        # The gateway already admitted only the authorized user in his private chat; checked again
        # here because these buttons act on the server (defense in depth, same Telegram ID lock).
        if (
            uid != self.gw.authorized_user_id
            or msg is None
            or msg.chat.type != "private"
            or msg.chat.id != uid
        ):
            self.db.audit(
                f"telegram:{uid}", "incident.callback", "refused", metadata={"data": str(q.data)[:40]}
            )
            await self.gw.bot.answer_callback_query(q.id, text="Not allowed.")
            return
        actor = f"telegram:{int(uid)}"
        parsed = incidents.parse_callback(q.data)
        inc = incidents.incident(self.db, parsed[0]) if parsed else None
        if inc is None:
            await self.gw.bot.answer_callback_query(q.id, text="Unknown incident.")
            return
        iid, action = inc["incident_id"], parsed[1]
        note = ""
        if action == "details":
            answer = await self._answer(inc)
            where, conv = self._where(inc)
            self.db.enqueue_outbound(
                self.chat_id,
                where,
                pilot_says(incidents.details_text(inc, answer)),
                conv,
                None,
                f"{incidents.OUT_KIND_PREFIX}{iid}",
            )
            note = "Details posted."
        elif action == "mute":
            until = iso(self.db.clock() + timedelta(seconds=self.cfg.incident_mute_s))
            note = "Muted for 6 h." if incidents.mute(self.db, iid, until, actor) else "Already resolved."
        elif action == "resolve":
            note = "Resolved." if incidents.resolve(self.db, iid, actor) else "Already resolved."
        elif action == "fix":
            note = await self._ask_fix(inc, update, actor)
        elif action == "thread":
            note = await self._open_thread(iid, actor)
        await self.gw.bot.answer_callback_query(q.id, text=note[:190])
        await self.deliver()  # apply the edit (status, counter, buttons)
        await self.gw.flush_outbox()

    def _open_fix_task(self, inc) -> int | None:
        """The 'Ask Shelly to fix' task of this incident while it is still open, else None."""
        tid = inc["fix_task_id"]
        if tid is None:
            return None
        t = self.db.task(tid)
        return tid if t is not None and t["status"] not in FINAL_TASK_STATES else None

    async def _ask_fix(self, inc, update, actor: str) -> str:
        iid = inc["incident_id"]
        # a double tap (or a tap while Shelly is still on it) does not start a second fix task; a
        # replay of the same update is also deduped by submit_chat (source update id)
        busy = self._open_fix_task(inc)
        if busy is not None:
            return "Already working on it."
        answer = await self._answer(inc)
        inc = incidents.incident(self.db, iid)  # re-read after the await (another tap may have won)
        busy = self._open_fix_task(inc)
        if busy is not None:
            return "Already working on it."
        where, _ = self._where(inc)
        tid = self.service.submit_chat(
            self.chat_id,
            where,
            f"Ask Shelly to fix incident #{iid} ({inc['service']})",
            update.update_id,
            None,
            preamble=incidents.incident_preamble(inc, incidents.FIX_INSTRUCTION, answer),
        )
        with self.db.tx() as c:
            c.execute("UPDATE incident SET fix_task_id=? WHERE incident_id=?", (tid, iid))
        self.db.audit(actor, "incident.ask_fix", "ok", entity=f"incident:{iid}", metadata={"task": tid})
        await self.gw._typing(self.chat_id, where, tid)
        return f"Asked {agent_label(SHELLY)}."

    async def _open_thread(self, iid: int, actor: str) -> str:
        async with self._lock:  # a double tap never creates two topics
            inc = incidents.incident(self.db, iid)
            if inc["own_thread_id"] is not None:
                return "The thread exists."
            title = self._thread_title(inc)
            try:
                topic = await self.gw.bot.create_forum_topic(chat_id=self.chat_id, name=title)
            except TelegramError as e:
                self.db.audit(
                    actor,
                    "telegram.create_topic",
                    "error",
                    entity=f"incident:{iid}",
                    metadata={"error": str(e)[:200]},
                )
                return "Could not create the thread."
            thread = topic.message_thread_id
            key = f"{incidents.THREAD_PREFIX}{iid}"
            with self.db.tx() as c:
                self.db.save_topic(self.chat_id, key, thread, title, SHELLY)
                c.execute(
                    "UPDATE incident SET own_thread_id=?, notify_state=CASE notify_state WHEN 'none'"
                    " THEN 'edit' ELSE notify_state END, updated_at=? WHERE incident_id=?",
                    (thread, self.db.now(), iid),
                )
                self.db.audit(
                    actor,
                    "incident.thread",
                    "ok",
                    entity=f"incident:{iid}",
                    metadata={"message_thread_id": thread},
                )
            inc = incidents.incident(self.db, iid)
        answer = await self._answer(inc)
        conv = self._conv(thread, key, title)
        self.db.enqueue_outbound(
            self.chat_id,
            thread,
            pilot_says(
                f"{title}: everything you write here goes to {agent_label(SHELLY)} with this incident's "
                "context.\n\n" + incidents.details_text(inc, answer),
            ),
            conv,
            None,
            f"{incidents.OUT_KIND_PREFIX}{iid}",
        )
        return "Thread opened."

    # ---- messages ----------------------------------------------------------------------------

    async def on_message(self, update) -> bool:
        """Messages in the Selfheal topic or an incident topic: a chat task for Shelly with the
        context in front. Returns False for every other topic (normal routing)."""
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        topic = self.service.topic_for(chat_id, thread_id)
        inc = None
        if topic.key.startswith(incidents.THREAD_PREFIX):
            inc = incidents.incident_for_thread(self.db, chat_id, thread_id)
        elif topic.key == incidents.TOPIC_KEY:
            r = m.reply_to_message
            # in a topic every message "replies" to the topic's first message; only a real reply counts
            if r is not None and r.message_id != thread_id:
                inc = incidents.incident_for_message(self.db, chat_id, r.message_id)
        else:
            return False
        if inc is not None:
            answer = await self._answer(inc)
            pre = incidents.incident_preamble(inc, None, answer)
        else:
            tail = await asyncio.to_thread(incidents.read_log_tail, self.cfg.selfheal_dir)
            pre = incidents.selfheal_preamble(incidents.open_incidents(self.db), tail)
        tid = self.service.submit_chat(
            chat_id, thread_id, m.text.strip(), update.update_id, m.message_id, preamble=pre
        )
        await self.gw._typing(chat_id, thread_id, tid)
        return True

    # ---- loop --------------------------------------------------------------------------------

    async def tick(self) -> None:
        """One round. Each step has its own guard: a failing ingest or Telegram delivery never
        skips the Pushover fallback (the step that matters most when something is broken)."""
        cfg = self.cfg
        try:
            await asyncio.to_thread(incidents.ingest_spool, self.db, cfg.incident_spool_dir)
        except Exception:  # noqa: BLE001 - logged; the next round retries
            log.exception("incident spool ingest failed")
        try:
            await self.deliver()
        except Exception:  # noqa: BLE001 - Telegram trouble: the fallback below covers it
            log.exception("incident delivery failed")
        try:
            await asyncio.to_thread(
                incidents.pushover_fallback,
                self.db,
                cfg.incident_pushover_after_s,
                cfg.pushover_env,
                self.sender,
            )
        except Exception:  # noqa: BLE001
            log.exception("incident Pushover fallback failed")
        if time.monotonic() - self._last_prune > PRUNE_EVERY_S:
            self._last_prune = time.monotonic()
            try:
                await asyncio.to_thread(incidents.prune_spool, cfg.incident_spool_dir, cfg.incident_keep_days)
            except Exception:  # noqa: BLE001
                log.exception("incident spool prune failed")

    async def loop(self, stop: asyncio.Event) -> None:
        try:  # the topic exists from the start, so the owner can write there before any incident
            await self.ensure_topic()
        except Exception:  # noqa: BLE001 - retried by deliver() on the first incident
            log.exception("Selfheal topic not ensured at start")
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - one bad round must not stop the loop
                log.exception("incident round failed")
            try:
                await asyncio.wait_for(stop.wait(), self.cfg.incident_scan_s)
            except TimeoutError:
                pass
