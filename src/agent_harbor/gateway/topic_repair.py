"""Self-healing bot topics (task 0021): one shared helper for every send into a topic.

When Telegram refuses a message because its topic is closed or was deleted, the helper reopens the
topic (closed) or creates it again under the same name (deleted), repoints every stored reference
to the new thread id (Database.move_topic: topic row, conversation, project binding, incidents,
unsent outbox rows) and the caller resends once. Used by the outbox (so incident posts and all
replies heal), by /projects ("still here") and by the /topics buttons.

Never loops: one repair per topic per send attempt; a second failure falls back to the main chat
with a note, so the message is never lost. Repairs are serialized by one lock, and a topic that
another sender already moved is not recreated twice (the old id maps to the new one).

Circuit breaker (review fix): at most one recreate per topic (topic_key) per BREAKER_WINDOW_S. The
last recreate time is read from the audit log, so it survives a restart. If the topic still fails
inside the window (the fresh thread is refused too, or Telegram refuses to create topics), the
topic is "tripped": until the window ends its messages go straight to the main chat, nothing is
recreated or moved again, and the "could not reach" note is posted once per window, not per
message. A /topics or /projects button press (force=True) is the owner asking explicitly: it ignores
the window and clears the trip.

Network errors on createForumTopic propagate (the outbox keeps the row pending and retries it);
they never reroute a message to the main chat by themselves.

Dedicated incident threads (topic_key incident:<id>) are never recreated: their messages go to the
Selfheal topic instead and the incident's thread id is cleared ("Open thread" makes a new one).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

from agent_harbor import incidents
from agent_harbor.agents import pilot_says
from agent_harbor.db.repository import parse_iso

log = logging.getLogger("agent_harbor.gateway.topics")

# Telegram's wording (PTB strips "Bad Request: "): a deleted topic is reported as "message thread
# not found" (seen live), TOPIC_DELETED or TOPIC_ID_INVALID; a closed one as TOPIC_CLOSED.
_DELETED = ("thread not found", "topic_deleted", "topic_id_invalid")
_CLOSED = ("topic_closed",)

BREAKER_WINDOW_S = 30 * 60  # at most one recreate per topic per 30 min


def transient(e: BaseException) -> bool:
    """A network-level failure worth retrying later (PTB's BadRequest subclasses NetworkError, so
    a refusal such as "not enough rights" is NOT transient)."""
    if isinstance(e, RetryAfter):
        return True
    return isinstance(e, NetworkError) and not isinstance(e, BadRequest)


def topic_error(e: BaseException) -> str | None:
    """'deleted', 'closed' or None (not a topic problem)."""
    if not isinstance(e, BadRequest):
        return None
    text = str(e).lower()
    if any(k in text for k in _DELETED):
        return "deleted"
    if any(k in text for k in _CLOSED):
        return "closed"
    return None


class TopicRepair:
    def __init__(self, gateway):
        self.gw = gateway
        self._lock = asyncio.Lock()
        self._moved: dict[tuple[int, int], int] = {}  # (chat, old thread) -> new thread
        self._tripped: dict[tuple[int, str], datetime] = {}  # (chat, topic_key) -> trip time
        self._noted: dict[tuple[int, str], datetime] = {}  # (chat, key) -> last fallback note

    @property
    def db(self):
        return self.gw.service.db

    # ---- circuit breaker ------------------------------------------------------------------

    def _within(self, when: datetime | None) -> bool:
        return when is not None and self.db.clock() - when < timedelta(seconds=BREAKER_WINDOW_S)

    def _key(self, chat_id: int, thread_id: int | None) -> str | None:
        row = self.db.topic_by_thread(chat_id, thread_id)
        return row["topic_key"] if row is not None else None

    def _last_recreate(self, key: str) -> datetime | None:
        """Persisted part of the breaker: the newest successful recreate of this topic (audit)."""
        r = self.db.one(
            "SELECT MAX(ts) FROM audit_event WHERE operation='telegram.recreate_topic' AND result='ok'"
            " AND entity=?",
            (key[:100],),
        )
        return parse_iso(r[0]) if r is not None and r[0] else None

    def moved_to(self, chat_id: int, thread_id: int) -> int | None:
        """The thread an earlier repair in this process moved `thread_id` to, if any."""
        return self._moved.get((chat_id, thread_id))

    def trip(self, chat_id: int, key: str | None) -> None:
        if key is not None and not self._within(self._tripped.get((chat_id, key))):
            self._tripped[(chat_id, key)] = self.db.clock()
            self.db.audit("coordinator", "telegram.topic_breaker", "tripped", entity=key[:100])
            log.warning("topic %s keeps failing: main chat for %d min", key, BREAKER_WINDOW_S // 60)

    def blocked(self, chat_id: int, thread_id: int | None) -> bool:
        """True while this topic's breaker is tripped: send to the main chat without trying it."""
        if not self._tripped or thread_id is None:
            return False
        key = self._key(chat_id, thread_id)
        return key is not None and self._within(self._tripped.get((chat_id, key)))

    def trip_thread(self, chat_id: int, thread_id: int | None) -> None:
        """The topic still refused right after a repair: trip its breaker."""
        self.trip(chat_id, self._key(chat_id, thread_id))

    # ---- repair ---------------------------------------------------------------------------

    def _incident_fallback(self, chat_id: int, thread_id: int) -> int | None:
        """A dedicated incident thread is gone: clear the incident's thread id (and its topic row),
        move its pending posts to the Selfheal topic and return that thread (None if no Selfheal
        topic either: the caller uses the main chat)."""
        sh = self.db.topic_by_key(chat_id, incidents.TOPIC_KEY)
        to = int(sh["message_thread_id"]) if sh is not None else None
        with self.db.tx() as c:
            # an incident whose own thread is this one (chat_id can still be unset on the row)
            c.execute(
                "UPDATE incident SET own_thread_id=NULL WHERE own_thread_id=?"
                " AND (chat_id=? OR chat_id IS NULL)",
                (thread_id, chat_id),
            )
            c.execute(
                "DELETE FROM topic WHERE chat_id=? AND message_thread_id=? AND topic_key LIKE ?",
                (chat_id, thread_id, incidents.THREAD_PREFIX + "%"),
            )
            c.execute(
                "UPDATE outbound_message SET message_thread_id=? WHERE chat_id=? AND message_thread_id=?"
                " AND status IN ('pending','sending')",
                (to, chat_id, thread_id),
            )
        self.db.audit(
            "coordinator",
            "telegram.incident_thread_gone",
            "ok",
            metadata={"old_thread": thread_id, "to_thread": to},
        )
        log.warning("incident thread %s is gone: posting in the Selfheal topic (%s)", thread_id, to)
        if to is not None:
            self._moved[(chat_id, thread_id)] = to
        return to

    async def repair(self, chat_id: int, thread_id: int, kind: str, force: bool = False) -> int | None:
        """Make the bot topic `thread_id` usable again. Returns the thread to send to (the same id
        after a reopen, a new one after a recreate, the Selfheal topic for a gone incident thread)
        or None (not a bot topic, breaker tripped, or Telegram refused: the caller falls back to
        the main chat). NetworkError/RetryAfter from createForumTopic propagate (retry later)."""
        async with self._lock:
            row = self.db.topic_by_thread(chat_id, thread_id)
            if row is None:
                # already recreated by an earlier send (its rows were repointed): reuse that one
                moved = self._moved.get((chat_id, thread_id))
                if moved is not None:
                    return moved
                if incidents.incident_for_thread(self.db, chat_id, thread_id) is not None:
                    return self._incident_fallback(chat_id, thread_id)
                return None
            key = row["topic_key"]
            if key.startswith(incidents.THREAD_PREFIX):
                return self._incident_fallback(chat_id, thread_id)
            if force:
                self._tripped.pop((chat_id, key), None)
            elif self._within(self._tripped.get((chat_id, key))):
                return None
            if kind == "closed":
                try:
                    await self.gw.bot.reopen_forum_topic(chat_id=chat_id, message_thread_id=thread_id)
                    self.db.audit("coordinator", "telegram.reopen_topic", "ok", entity=key[:100])
                    log.warning("topic %s (%s) was closed: reopened", thread_id, row["name"])
                    return thread_id
                except TelegramError as e:  # e.g. not closed after all, or deleted: recreate below
                    if transient(e):
                        raise
                    log.warning("reopen of topic %s failed (%s); recreating it", thread_id, e)
            if not force and self._within(self._last_recreate(key)):
                # recreated less than BREAKER_WINDOW_S ago and already failing again: stop here
                self.trip(chat_id, key)
                return None
            try:
                topic = await self.gw.bot.create_forum_topic(chat_id=chat_id, name=row["name"])
            except TelegramError as e:
                if transient(e):
                    raise  # the outbox keeps the row pending and retries it (counts an attempt)
                self.db.audit(
                    "coordinator",
                    "telegram.create_topic",
                    "error",
                    entity=key[:100],
                    metadata={"error": str(e)[:200], "repair_of": thread_id},
                )
                log.warning("could not recreate topic %s (%s): %s", thread_id, row["name"], e)
                self.trip(chat_id, key)  # Telegram refuses topics: no create attempt per message
                return None
            new = int(topic.message_thread_id)
            self.db.move_topic(chat_id, thread_id, new)
            self._moved[(chat_id, thread_id)] = new
            self.db.audit(
                "coordinator",
                "telegram.recreate_topic",
                "ok",
                entity=key[:100],
                metadata={"old_thread": thread_id, "message_thread_id": new},
            )
            log.warning("topic %s (%s) was deleted: recreated as %s", thread_id, row["name"], new)
            return new

    def topic_name(self, chat_id: int, thread_id: int | None) -> str:
        row = self.db.topic_by_thread(chat_id, thread_id)
        return row["name"] if row is not None else "that topic"

    async def fallback_note(self, chat_id: int, name: str, key: str | None = None) -> None:
        """Before a message goes to the main chat instead of its topic: say so, in the main chat,
        at most once per topic per BREAKER_WINDOW_S (not once per message)."""
        k = (chat_id, key or f"name:{name}")
        if self._within(self._noted.get(k)):
            return
        self._noted[k] = self.db.clock()
        await self.gw.send_formatted(
            chat_id, pilot_says(f"Could not reach the topic {name}; posting here instead.")
        )

    async def send(
        self, chat_id: int, thread_id: int | None, text: str, reply_markup=None, force: bool = False
    ):
        """send_formatted into a topic, healing it once if needed. Returns (message, thread used).
        force=True (a button the owner pressed): ignore the breaker window."""
        try:
            return await self.gw.send_formatted(chat_id, text, thread_id, reply_markup), thread_id
        except BadRequest as e:
            kind = topic_error(e)
            if kind is None or thread_id is None:
                raise
            name = self.topic_name(chat_id, thread_id)
            key = self._key(chat_id, thread_id)
            new = await self.repair(chat_id, thread_id, kind, force=force)
        if new is not None:
            try:
                return await self.gw.send_formatted(chat_id, text, new, reply_markup), new
            except BadRequest as e:
                if topic_error(e) is None:
                    raise
                self.trip_thread(chat_id, new)
        await self.fallback_note(chat_id, name, key)
        return await self.gw.send_formatted(chat_id, text, None, reply_markup), None
