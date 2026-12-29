"""/projects for the Telegram gateway (WP4): list the projects on both machines as a pick list;
picking one opens (or reuses) a forum topic bound permanently to that project directory.

The Telegram-specific part only. Listing, bindings and routing live in agent_harbor.project_topics
(caller-neutral, for a future family bot too). The listing never blocks the event loop: HomeData
is read in a thread with a timeout.
"""

from __future__ import annotations

import asyncio
import logging

from telegram.error import TelegramError

from agent_harbor.agents import display_name
from agent_harbor.coordinator.folder_onboard import make_codable_markup
from agent_harbor.coordinator.service import pilot_says
from agent_harbor.project_topics import (
    DEFAULT_SCOPE,
    Catalog,
    ProjectRef,
    bind_project,
    binding_for,
    catalog,
    machine_label,
    on_homedata,
    topic_title,
)

log = logging.getLogger("agent_harbor.gateway.projects")
MAX_BUTTONS = 90  # Telegram allows 100 buttons per keyboard


def render(cat: Catalog) -> tuple[str, dict | None]:
    lines = []
    if cat.projects:
        lines.append(
            "Projects. Pick one to open its topic; messages there run on that machine, in the "
            "project's folder, with its CLAUDE.md and README loaded."
        )
    else:
        lines.append("No projects found.")
    lines += cat.notes
    if len(cat.projects) > MAX_BUTTONS:
        lines.append(f"Showing the first {MAX_BUTTONS} of {len(cat.projects)}.")
    markup = None
    if cat.projects:
        markup = {
            "inline_keyboard": [
                [{"text": f"{machine_label(p.machine)} · {p.name}"[:60], "callback_data": p.pick}]
                for p in cat.projects[:MAX_BUTTONS]
            ]
        }
    return pilot_says("\n".join(lines)), markup


class ProjectsCommand:
    def __init__(self, gateway, scope: str = DEFAULT_SCOPE, volume_check=None):
        # None: project_topics' default (volume_guard.require_volume, run inside homedata_io).
        # Not imported here: gateway/ must not import process-capable modules (test_phase1_rule1).
        self.gw = gateway
        self.scope = scope
        self.volume_check = volume_check
        self._lock = asyncio.Lock()  # one pick at a time: a double tap never creates two topics

    @property
    def service(self):
        return self.gw.service

    async def catalog(self) -> Catalog:
        if self.volume_check is None:
            return await catalog(self.service.db, self.service.cfg)
        return await catalog(self.service.db, self.service.cfg, self.volume_check)

    async def on_command(self, chat_id: int, thread_id: int | None, message_id: int) -> None:
        s, db = self.service, self.service.db
        topic = s.topic_for(chat_id, thread_id)
        conv = db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        cid = conv["conversation_id"]
        if db.inbound_message_exists(cid, message_id):
            return  # answered before a crash
        text, markup = render(await self.catalog())  # awaited outside any transaction
        with db.tx():
            db.add_message(cid, "in", "user", "/projects", telegram_message_id=message_id)
            db.enqueue_outbound(chat_id, thread_id, text, cid, None, "coordinator", reply_markup=markup)

    async def on_pick(self, query) -> None:
        """A project button. The gateway already checked the sender (authorized user, private chat)."""
        s, db = self.service, self.service.db
        msg = query.message
        chat_id = msg.chat.id
        origin_thread = getattr(msg, "message_thread_id", None)
        actor = f"telegram:{int(query.from_user.id)}"
        async with self._lock:
            ref = (await self.catalog()).find_pick(query.data or "")
            if ref is None:
                await self.gw.bot.answer_callback_query(
                    query.id, text="That project is not listed any more. Send /projects again."
                )
                return
            row = binding_for(db, self.scope, chat_id, ref.machine, ref.name)
            if row is not None:
                # surface the existing topic by posting into it, through the shared self-healing
                # send (task 0021): a closed topic is reopened, a deleted one is created again and
                # the binding follows the new thread id; if Telegram refuses, the main chat gets it.
                still = pilot_says(f"{topic_title(ref)}: still here.")
                old = row["message_thread_id"]
                try:
                    _, used = await self.gw.topics.send(chat_id, old, still, force=True)
                    if used is None:  # Telegram refused the topic: the post went to the main chat
                        note = f"Could not reach topic {topic_title(ref)}; posted in the main chat."
                    elif used != old:
                        note = f"Topic {topic_title(ref)} was deleted; created it again."
                    else:
                        note = f"Topic {topic_title(ref)} exists."
                except TelegramError:  # anything else (network): the outbox retries, as before
                    s.reply(chat_id, old, still)
                    note = f"Topic {topic_title(ref)}: Telegram did not answer; will post there shortly."
                await self.gw.bot.answer_callback_query(query.id, text=note[:190])
                await self.gw.flush_outbox()
                return
            title = topic_title(ref)
            try:
                await self._create_topic(chat_id, ref, actor)
            except TelegramError as e:
                await self.gw.bot.answer_callback_query(query.id, text="Could not create the topic.")
                s.reply(chat_id, origin_thread, pilot_says(f"Could not create the topic {title}: {e}."))
                await self.gw.flush_outbox()
                return
        s.reply(chat_id, origin_thread, pilot_says(f"Opened the topic {title}."))
        await self.gw.bot.answer_callback_query(query.id, text=f"Opened {title}.")
        await self.gw.flush_outbox()

    async def ensure_topic(self, chat_id: int, ref: ProjectRef, actor: str, note: str = "") -> int:
        """The thread of the project's topic, created (and bound) when it does not exist yet. Used by
        the project channel (task 0064) for a program's first post. Raises TelegramError."""
        async with self._lock:
            row = binding_for(self.service.db, self.scope, chat_id, ref.machine, ref.name)
            if row is not None:
                return int(row["message_thread_id"])
            thread, _ = await self._create_topic(chat_id, ref, actor, note)
        await self.gw.flush_outbox()
        return thread

    async def _create_topic(
        self, chat_id: int, ref: ProjectRef, actor: str, note: str = ""
    ) -> tuple[int, int]:
        """Create the forum topic, bind it and queue its intro. Caller holds self._lock."""
        s, db = self.service, self.service.db
        title = topic_title(ref)
        try:
            topic = await self.gw.bot.create_forum_topic(chat_id=chat_id, name=title)
        except TelegramError as e:
            db.audit(
                actor,
                "telegram.create_topic",
                "error",
                entity=ref.name[:100],
                metadata={"error": str(e)[:200]},
            )
            raise
        binding_id = bind_project(db, self.scope, chat_id, ref, topic.message_thread_id, actor)
        intro = (
            f"{title}: messages here go to {display_name(ref.machine, machine_label(ref.machine))} "
            f"on the {machine_label(ref.machine)} in {ref.path}, "
            "with the project's CLAUDE.md and README loaded."
        )
        if note:
            intro += f" {note}"
        if ref.machine == "mini-worker" and on_homedata(ref.path, s.cfg):
            # task 0039: a HomeData folder can become a harbor repo (reviewed /dev); MacBook and
            # internal-disk folders (task 0064: ~/Documents/Projects) cannot
            intro += " Reviewed code changes (/dev) need a harbor repo: press Make codable to set one up."
            db.enqueue_outbound(
                chat_id,
                topic.message_thread_id,
                pilot_says(intro),
                None,
                None,
                "coordinator",
                reply_markup=make_codable_markup(binding_id),
            )
        else:
            s.reply(chat_id, topic.message_thread_id, pilot_says(intro))
        return int(topic.message_thread_id), binding_id
