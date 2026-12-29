"""Telegram gateway.

- Long polling with getUpdates; the offset is derived from the stored update ids, so a restart
  never reprocesses or skips an update.
- Only the authorized numeric user in a private chat is served, on messages AND callback
  queries. Everyone else gets nothing back; the attempt is recorded in audit_event.
- Every reply carries the incoming message_thread_id (private-chat topics).
- All sends go through the outbound_message table (retry, Telegram message ids recorded).
Telegram holds no authoritative state; this module is replaceable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from agent_harbor import agents as registry
from agent_harbor import incidents
from agent_harbor import job_repair as JR  # task 0102 (F3): job repair Ask card buttons
from agent_harbor import travel as TRAVEL  # task 0113 (S2): trip calendar card buttons
from agent_harbor.ask import OUT_KIND as ASK_OUT_KIND  # 0143f: Ask card in the plain fallback
from agent_harbor.audit_sampler import AuditSampler
from agent_harbor.coordinator.service import PROJECT_PREFIX, TOPICS, Coordinator, pilot_says
from agent_harbor.gateway import family_card as FAMILY_CARD  # task 0140 (WP9)
from agent_harbor.gateway import subscriptions_command as SUBS  # task 0114 (S3): /subscriptions, sb: buttons
from agent_harbor.gateway import texts_command as TX_CMD  # task 0108 (M2): /texts
from agent_harbor.gateway import usage_model_commands as USAGE_MODEL  # task 0141: /usage, /model
from agent_harbor.gateway.actions_command import COMMANDS as ACTION_COMMANDS  # task 0115 (S4)
from agent_harbor.gateway.actions_command import ActionsDesk
from agent_harbor.gateway.ask_topic import AskTopic
from agent_harbor.gateway.attention_buttons import AttentionButtons
from agent_harbor.gateway.channel_topic import ChannelTopic
from agent_harbor.gateway.data_map_card import DataMapCard  # task 0082 (A2b)
from agent_harbor.gateway.drafts import STOP_UPDATE_FIELD, DraftStreamer  # task 0134 (WP5)
from agent_harbor.gateway.engine_buttons import EngineButtons
from agent_harbor.gateway.failures_command import COMMANDS as FAILURE_COMMANDS  # 0100 F1
from agent_harbor.gateway.failures_command import FailuresDesk
from agent_harbor.gateway.files_topic import FILES_COMMANDS, FilesDesk
from agent_harbor.gateway.incidents_topic import IncidentDesk
from agent_harbor.gateway.instructions_command import COMMANDS as INSTRUCTION_COMMANDS  # task 0080 (A3)
from agent_harbor.gateway.instructions_command import InstructionsDesk
from agent_harbor.gateway.matter_files import MatterFiles
from agent_harbor.gateway.matters_topic import COMMANDS as MATTER_COMMANDS
from agent_harbor.gateway.matters_topic import MattersDesk
from agent_harbor.gateway.memory_command import COMMANDS as MEMORY_COMMANDS  # task 0078
from agent_harbor.gateway.memory_command import MemoryDesk
from agent_harbor.gateway.profile_command import COMMANDS as PROFILE_COMMANDS  # task 0070
from agent_harbor.gateway.profile_command import ProfileDesk
from agent_harbor.gateway.projects_command import ProjectsCommand
from agent_harbor.gateway.rules_command import COMMANDS as RULES_COMMANDS  # W22
from agent_harbor.gateway.rules_command import RulesDesk
from agent_harbor.gateway.school_card import SchoolCard  # task 0112 (S1)
from agent_harbor.gateway.settings_command import COMMANDS as SETTINGS_COMMANDS  # task 0081
from agent_harbor.gateway.settings_command import SettingsDesk
from agent_harbor.gateway.task_buttons import TaskButtons  # task 0143: plain task notices
from agent_harbor.gateway.tg_format import (
    PARSE_MODE,
    TELEGRAM_LIMIT,
    html_to_plain,
    is_parse_error,
    render_chunks,
    split_plain,
)
from agent_harbor.gateway.topic_repair import TopicRepair, topic_error, transient
from agent_harbor.gateway.trackers_command import COMMANDS as TRACKER_COMMANDS  # task 0088 (A9)
from agent_harbor.gateway.trackers_command import TrackersDesk  # task 0088 (A9)
from agent_harbor.messages_send import CANCEL_KIND as TEXT_CARD_CANCELLED  # review r2b minor 2
from agent_harbor.project_topics import is_pick

log = logging.getLogger("agent_harbor.gateway")

MAX_TEXT = 4000  # Telegram's limit is 4096 characters
# Task 0143b: a message is never dropped for a rate limit (429 RetryAfter: the outbox waits) or a
# network error (it stays pending and is retried forever). MAX_SEND_ATTEMPTS counts only
# deterministic rejections (400/403); at the last one the text goes out once more as plain text,
# without buttons, in the main chat (`_plain_fallback`), and only if Telegram refuses that too is
# the row marked failed.
MAX_SEND_ATTEMPTS = 5
FALLBACK_MARK = "plain fallback: "  # last_error prefix: a plain-text fallback is under way (0143f)
CLAIM_STALE_S = 600  # a 'sending' claim older than this belongs to a dead flush
# Typing indicator while a user's message is handled. Telegram shows one sendChatAction for about
# 5 s, so it is re-sent every TYPING_INTERVAL_S until the reply is delivered, at most TYPING_CAP_S.
TYPING_INTERVAL_S = 4.0
TYPING_CAP_S = 600.0
TYPING_MAX_BACKOFF_S = 60.0
# A failed sendChatAction is logged at WARNING at most once per (chat, topic) per this many seconds
# (2026-10-27: failures were DEBUG only, so a typing indicator that never showed left no trace).
TYPING_WARN_EVERY_S = 600.0
# Bot private chats with topics: Telegram accepts a topic-scoped action (ok:true even for a topic
# that does not exist), but some clients do not show it. Also send one without the topic, which
# every client shows in the chat header, so the indicator is visible either way.
TYPING_CHAT_LEVEL_FALLBACK = True
TERMINAL_TASK_STATES = frozenset({"completed", "failed", "cancelled"})


def _retry_after_s(e: RetryAfter, default: float = 0.0) -> float:
    """RetryAfter.retry_after is an int or a timedelta depending on the library version."""
    ra = getattr(e, "retry_after", None) or default
    return ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)


# Commands answered by _command. Hidden ones (not in the menu or the short help) still work:
# context, task, retry, usage, search, project (alias kept for registered git projects), cancel
# (alias of /stop <n>), agents (alias of /status). /history and the old thread-id /topics are gone.
COMMANDS = (
    "start",
    "help",
    "status",
    "agents",
    "context",
    "tasks",
    "task",
    "stop",
    "cancel",
    "retry",
    "new",
    "project",
    "search",
    "usage",
)
# Answered elsewhere in _on_message (they create tasks or send buttons).
SPECIAL_COMMANDS = (
    "dev", "local", "projects", "topics", "selfheal", "codable", *MATTER_COMMANDS, *FILES_COMMANDS,
    *RULES_COMMANDS, *MEMORY_COMMANDS,
    *INSTRUCTION_COMMANDS,  # task 0080 (A3)
    *TRACKER_COMMANDS,  # task 0088 (A9)
    *FAILURE_COMMANDS,  # task 0100 (F1)
    *SUBS.COMMANDS,  # task 0114 (S3)
    *ACTION_COMMANDS,  # task 0115 (S4)
)

# The menu Telegram shows when the owner types '/' (setMyCommands at coordinator start, task 0021),
# from code so it cannot drift. The agent commands (/mini, /inky, ...) come from the registry.
_MENU_HEAD = (("status", "Who is online, backup, incidents"),)
_MENU_TAIL = (
    ("stop", "Stop the latest request in this topic"),
    ("new", "Fresh conversation in this topic"),
    ("projects", "Open a project folder as a topic"),
    ("topics", "Bring a topic back to the top"),
    ("selfheal", "Open selfheal incidents"),
    ("matters", "What Shelly is following up for you"),  # task 0047
    # wave B integration: the file pipeline (W10, W18) and rules (W22) commands
    ("find", "Search your saved files"),
    ("files", "Recent files"),
    ("inbox", "Files waiting for your decision"),
    ("rules", "Rules made from your corrections"),
    ("profile", "How Shelly writes for you"),
    ("memory", "What your agents remember about you"),  # task 0078
    ("instructions", "Standing instructions you approved"),  # task 0080 (menu entry: 0091 I1)
    ("trackers", "Topics you asked me to follow"),  # task 0088 (A9)
    ("failures", "Requests that failed and why"),  # task 0100 (F1)
    SUBS.MENU,  # task 0114 (S3)
    ("actions", "Things being tracked for you, with due dates"),  # task 0115 (S4)
    ("settings", "Names, quiet hours, brief times"),  # task 0081
    *USAGE_MODEL.MENU,  # task 0141
    ("reprocess", "Read a saved file again (/reprocess <id>)"),
    ("tasks", "What is running or queued"),
    ("help", "What the bot can do"),
)
TOPIC_PICK_PREFIX = "tp:"  # /topics buttons: tp:<topic rowid>
MAX_TOPIC_BUTTONS = 90
# '/word' or '/word@bot' at the start of a message is a command; '/Users/x' (a path) is not.
_COMMAND_WORD = re.compile(r"[A-Za-z0-9_]{1,32}(@[A-Za-z0-9_]+)?")
# '/tmp is full' is a sentence about a folder, not a command: a first word that is a common path
# root goes to the agent as text (compared lowercased; none of these is a bot command)
_PATH_ROOTS = frozenset(
    "tmp etc var opt usr private users volumes home bin sbin system library applications".split()
)


def command_word(text: str) -> tuple[str, str] | None:
    """(command word as typed, rest) when `text` is a bot command, else None (normal text).
    A command needs a non-space right after '/' ('/ hi' is text), a word of letters/digits/_
    (a '/' inside, as in '/usr/local', makes it a path) and must not be a path root ('/tmp ...')."""
    if not text.startswith("/") or len(text) < 2 or text[1].isspace():
        return None
    parts = text[1:].split(None, 1)  # any whitespace ends the command word ('/mini\nhi')
    word, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    if not _COMMAND_WORD.fullmatch(word) or word.split("@", 1)[0].lower() in _PATH_ROOTS:
        return None
    return word, rest


def agent_commands() -> dict[str, str]:
    """command -> agent id, from the registry; a name that clashes with a built-in is skipped."""
    out = {}
    for cmd, _ in registry.commands():
        if cmd in COMMANDS or cmd in SPECIAL_COMMANDS:
            log.warning("agent command /%s clashes with a built-in command; ignored", cmd)
            continue
        out[cmd] = registry.by_command(cmd)
    return out


def menu_commands() -> list[tuple[str, str]]:
    """(command, description) in menu order: status, the agents' own commands (/mini, /inky),
    stop, new, projects, topics, selfheal, tasks, help."""
    cmds = agent_commands()
    agent_items = []
    for c, a in cmds.items():
        p = registry.profile(a)
        agent_items.append((c, f"Ask {p.name} {p.emoji}"))
    return [*_MENU_HEAD, *agent_items, *_MENU_TAIL]


def split_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    """Plain-text split counting UTF-16 units, Telegram's unit (the HTML path uses
    tg_format.split_html)."""
    return split_plain(text, limit)


def _legacy_split_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    """The pre-0018 split (len() based), kept ONLY to finish outbox rows that the old gateway had
    partly sent (legacy_plain_split, migration 0012): their chunks_sent counts these chunks."""
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return chunks


_HISTORY_ARG = re.compile(r"[0-9]{1,6}")


# Service messages Telegram generates when the bot itself creates or edits a topic (/start,
# /project). They arrive as ordinary 'message' updates with no text; they are not user input.
SERVICE_FIELDS = (
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "general_forum_topic_hidden",
    "general_forum_topic_unhidden",
)


def is_own_service_update(update: Update, authorized_user_id: int, bot_id: int | None) -> bool:
    """True for a service message about the authorized private chat's topics (no user content),
    or any message the bot itself sent there. These are skipped quietly: not processed as user
    messages and not audited as a stranger. A stranger's service message stays 'rejected'."""
    m = update.message
    if m is None or update.callback_query is not None:
        return False
    chat = m.chat
    if chat is None or chat.type != "private" or chat.id != authorized_user_id:
        return False
    sender = m.from_user
    from_bot = sender is not None and (sender.is_bot or (bot_id is not None and sender.id == bot_id))
    service = not m.text and any(getattr(m, f, None) is not None for f in SERVICE_FIELDS)
    return service or from_bot


def parse_history_arg(arg: str) -> int | None:
    """'' -> 10; ASCII digits -> clamped to 1..50; anything else -> None (usage message)."""
    arg = arg.strip()
    if not arg:
        return 10
    if not _HISTORY_ARG.fullmatch(arg):
        return None
    return max(1, min(int(arg), 50))


class TelegramGateway:
    def __init__(self, bot: Bot, service: Coordinator, authorized_user_id: int, poll_timeout_s: int = 30):
        self.bot = bot
        self.service = service
        self.db = service.db
        self.authorized_user_id = authorized_user_id
        self.poll_timeout_s = poll_timeout_s
        self._flush_lock = asyncio.Lock()
        self.audit_sampler = AuditSampler()
        self.projects = ProjectsCommand(self)  # WP4 /projects (pick list + project topics)
        self._init_typing_state()
        self.typing_interval_s = TYPING_INTERVAL_S
        self.typing_cap_s = TYPING_CAP_S
        self.incidents = IncidentDesk(self)  # task 0015: the Selfheal topic
        self.topics = TopicRepair(self)  # task 0021: closed/deleted bot topics heal themselves
        self.asks = AskTopic(self)  # task 0033: answers to Ask-the owner questions
        self.channel = ChannelTopic(self)  # task 0064: project channel (programs post and ask)
        self.matters = MattersDesk(self)  # task 0047: the Matters topic, /matters /jobs /watch
        self.engine = EngineButtons(self)  # task 0048: [Undo] buttons and "handle this"
        self.files = FilesDesk(self)  # W10: uploads -> harbor-files, file cards, /find /files /inbox
        self.rules = RulesDesk(self)  # W22: /rules, rules spool, Sunday review
        self.profile = ProfileDesk(self)  # task 0070: /profile and the profile cards
        self.memory = MemoryDesk(self)  # task 0078: /memory and the memory buttons
        self.instructions = InstructionsDesk(self)  # task 0080 (A3): /instructions and its cards
        self.settings = SettingsDesk(self)  # task 0081: /settings, setting cards, settings cache
        self.data_map = DataMapCard(self)  # task 0082 (A2b): the data map card's buttons
        self.school = SchoolCard(self)  # task 0112 (S1): the school brief's [Remind me n]
        self.trackers = TrackersDesk(self)  # task 0088 (A9): /trackers, /tracker <n>, tracker buttons
        self.failures = FailuresDesk(self)  # task 0100 (F1): /failures, /failure <n>, its buttons
        self.subscriptions = SUBS.SubscriptionsDesk(self)  # task 0114 (S3)
        self.matter_files = MatterFiles(self)  # W21: attachments/downloads -> matter card filing rows
        self.attention = AttentionButtons(self)  # task 0083: [Useful] [Not for me], summary feedback
        self.task_buttons = TaskButtons(self)  # task 0143: [Run again] [Drop] [Details]
        self.drafts = DraftStreamer(self)  # task 0134 (WP5): 👀, drafts / edit fallback, Stop
        self.agent_commands = agent_commands()

    async def register_commands(self) -> bool:
        """setMyCommands for the default scope and for private chats (the more specific scope wins
        in Telegram, so both are set). Best effort: a failure is logged, the bot still works."""
        cmds = [BotCommand(c, d[:256]) for c, d in menu_commands()]
        try:
            for scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats()):
                await self.bot.set_my_commands(cmds, scope=scope)
        except TelegramError as e:
            log.warning("setMyCommands failed: %s", e)
            return False
        log.info("bot commands registered: %s", " ".join(c.command for c in cmds))
        return True

    # ---- inbound ---------------------------------------------------------------------------

    async def handle_update(self, update: Update) -> str:
        """Dedupe, authorize and process one update. Returns the final status (for tests/logs)."""
        stopped = DraftStreamer.stopped_generation(update)  # task 0134: the draft's stop control
        if stopped is not None:
            return await self.drafts.on_stopped_generation(update, stopped)
        kind = "callback_query" if update.callback_query else "message" if update.message else "other"
        user = update.effective_user
        chat = update.effective_chat
        # A stranger's update is kept only as an id (for dedupe and the offset), never its content.
        own = is_own_service_update(update, self.authorized_user_id, self._bot_id())
        keep = self._authorized(update) and not own
        payload = json.dumps(update.to_dict(), sort_keys=True) if keep else "{}"
        if not self.db.record_update(
            update.update_id, kind, user.id if user else None, chat.id if chat else None, payload
        ):
            log.info("duplicate update %s ignored", update.update_id)
            return "duplicate"
        if own:  # e.g. forum_topic_created by our own createForumTopic: nothing to do, no audit
            self.db.finish_update(update.update_id, "processed")
            return "ignored"
        return await self._process(update, kind)

    def _bot_id(self) -> int | None:
        try:
            return int(self.bot.id)  # set once the bot is initialized (get_me); else from the token
        except Exception:  # noqa: BLE001 - unknown id: the is_bot flag alone decides
            return None

    def _init_typing_state(self) -> None:
        """Typing indicator state. Only touched on the event loop; the loops themselves never read
        the database or the disk. One loop per (chat, thread), shared by every pending task there."""
        self._typing_loops: dict[tuple[int, int | None], asyncio.Task] = {}
        self._typing_tasks: dict[tuple[int, int | None], set[int]] = {}  # pending task ids per place
        self._typing_place: dict[int, tuple[int, int | None]] = {}  # task id -> (chat, thread)
        self._typing_deadline: dict[tuple[int, int | None], float] = {}  # cap, from the newest task
        # Telegram rate limit (429) seen by typing or by a real send: typing stays quiet until then,
        # so it never competes with replies for the per-chat budget.
        self._typing_quiet_until = 0.0
        self._send_not_before = 0.0  # outbox: after a 429 on a real send, no flush before this
        self._typing_warned_at: dict[tuple[int, int | None], float] = {}  # rate limit for warnings

    async def _typing(self, chat_id: int, thread_id: int | None, task_id: int | None) -> None:
        """Typing indicator instead of a "working…" message, for a task whose worker is online
        (queued behind other work or running). A task queued for an offline worker already got a
        "queued" note and may wait for hours, so it shows no typing. Best effort: never affects
        the task."""
        if task_id is None or task_id in self._typing_place or not self.service.starts_now(task_id):
            return
        place = (chat_id, thread_id)
        clock = asyncio.get_running_loop()
        self._typing_tasks.setdefault(place, set()).add(task_id)
        self._typing_place[task_id] = place
        self._typing_deadline[place] = clock.time() + self.typing_cap_s
        loop = self._typing_loops.get(place)
        if loop is not None and not loop.done():
            return  # the loop for this chat/topic already runs; it now also waits for this task
        loop = asyncio.create_task(
            self._typing_loop(chat_id, thread_id, self.typing_interval_s, self.typing_cap_s),
            name=f"typing:{chat_id}:{thread_id}",
        )
        self._typing_loops[place] = loop
        loop.add_done_callback(lambda t, p=place: self._typing_done(p, t))
        log.info("typing started: chat %s topic %s (task %s)", chat_id, thread_id, task_id)
        await asyncio.sleep(0)  # let the first sendChatAction go out now, not one interval later

    def _typing_done(self, place: tuple[int, int | None], loop: asyncio.Task) -> None:
        if self._typing_loops.get(place) is not loop:
            return
        del self._typing_loops[place]  # ended by itself (cap, nothing pending) or cancelled
        why = "cancelled" if loop.cancelled() else "cap reached or nothing pending"
        log.info("typing stopped: chat %s topic %s (%s)", place[0], place[1], why)
        self._typing_deadline.pop(place, None)
        for tid in self._typing_tasks.pop(place, set()):
            self._typing_place.pop(tid, None)

    async def _typing_loop(self, chat_id: int, thread_id: int | None, interval: float, cap: float) -> None:
        """Re-send 'typing' to the chat AND topic every interval until no task is pending there, the
        cap (counted from the newest task) or cancel. Telegram errors never stop it (WARNING log,
        rate-limited per chat/topic by _typing_warn). It
        never delays a real reply: it skips a beat while the outbox is sending, and a 429 (here or
        on a send) silences all typing for retry_after, doubling up to TYPING_MAX_BACKOFF_S. It
        holds no lock while it waits. No database or disk access here."""
        clock = asyncio.get_running_loop()
        place = (chat_id, thread_id)
        own_deadline = clock.time() + cap
        delay = interval
        sent_once = False
        while True:
            deadline = self._typing_deadline.get(place, own_deadline)
            pending = self._typing_tasks.get(place)
            if clock.time() >= deadline or (pending is not None and not pending):
                return
            if clock.time() >= self._typing_quiet_until and not self._flush_lock.locked():
                try:
                    await self._send_typing(chat_id, thread_id)
                    delay = interval
                    if not sent_once:
                        sent_once = True  # proof in the log that Telegram accepted it
                        log.info("typing accepted by Telegram: chat %s topic %s", chat_id, thread_id)
                except RetryAfter as e:
                    delay = min(max(_retry_after_s(e), delay * 2, interval), TYPING_MAX_BACKOFF_S)
                    self._typing_quiet_until = max(self._typing_quiet_until, clock.time() + delay)
                    self._typing_warn(place, f"rate limited (429); next try in {delay:.0f}s")
                except TelegramError as e:
                    self._typing_warn(place, f"{type(e).__name__}: {e}")
                except Exception as e:  # noqa: BLE001 - best effort, never kills the gateway
                    self._typing_warn(place, f"{type(e).__name__}: {e}")
            left = self._typing_deadline.get(place, own_deadline) - clock.time()
            if left <= 0:
                return
            await asyncio.sleep(min(delay, left))

    async def _send_typing(self, chat_id: int, thread_id: int | None) -> None:
        """One beat: the topic-scoped action and, in a topic, the chat-level fallback (see
        TYPING_CHAT_LEVEL_FALLBACK). The topic call goes first; if it fails the chat-level call is
        still sent this beat, then the topic error is raised for the loop (429 backoff, warning)."""
        try:
            await self.bot.send_chat_action(chat_id=chat_id, action="typing", message_thread_id=thread_id)
        except RetryAfter:
            raise  # rate limited: no second call this beat
        except Exception:
            # the topic call failed (e.g. thread gone): still show typing at chat level this beat,
            # then let the loop handle the original error (429 backoff, warning)
            if thread_id is not None and TYPING_CHAT_LEVEL_FALLBACK:
                try:
                    await self.bot.send_chat_action(chat_id=chat_id, action="typing")
                except Exception:  # noqa: BLE001 - the first error is the one reported
                    pass
            raise
        if thread_id is not None and TYPING_CHAT_LEVEL_FALLBACK:
            await self.bot.send_chat_action(chat_id=chat_id, action="typing")

    def _typing_warn(self, place: tuple[int, int | None], what: str) -> None:
        """WARNING for a failed typing send, at most once per chat/topic per TYPING_WARN_EVERY_S."""
        now = asyncio.get_running_loop().time()
        last = self._typing_warned_at.get(place)
        if last is not None and now - last < TYPING_WARN_EVERY_S:
            log.debug("typing indicator not sent (chat %s topic %s): %s", place[0], place[1], what)
            return
        self._typing_warned_at[place] = now
        log.warning("typing indicator not sent (chat %s topic %s): %s", place[0], place[1], what)

    def stop_typing(self, task_id: int | None) -> None:
        """This task's reply (or failure/cancel notice) went out: it no longer keeps the typing of
        its chat/topic alive. The loop stops when no other task there is pending."""
        place = self._typing_place.pop(task_id, None) if task_id is not None else None
        if place is None:
            return
        pending = self._typing_tasks.get(place)
        if pending is not None:
            pending.discard(task_id)
            if pending:
                return
        self._typing_tasks.pop(place, None)
        self._typing_deadline.pop(place, None)
        loop = self._typing_loops.pop(place, None)
        if loop is not None:
            loop.cancel()
            log.info("typing stopped: chat %s topic %s (task %s finished)", place[0], place[1], task_id)

    async def stop_all_typing(self) -> None:
        """Cancel every typing loop and wait for them (coordinator stop): no leaked tasks."""
        loops = list(self._typing_loops.values())
        self._typing_loops.clear()
        self._typing_tasks.clear()
        self._typing_place.clear()
        self._typing_deadline.clear()
        for loop in loops:
            loop.cancel()
        if loops:
            await asyncio.gather(*loops, return_exceptions=True)

    def _reap_typing(self) -> None:
        """Safety net for replies that never pass through _deliver with the task's agent row
        (cancelled task, plan answered by children, send failed): a task that is finished, or
        gone, stops keeping the typing alive. Runs in the outbox flush, which already uses the
        database."""
        for tid in list(self._typing_place):
            t = self.db.task(tid)
            if t is None or t["status"] in TERMINAL_TASK_STATES:
                self.stop_typing(tid)

    async def recover(self) -> int:
        """Process updates stored but not finished before a crash. Returns how many."""
        rows = self.db.unfinished_updates()
        for row in rows:
            update = Update.de_json(json.loads(row["payload"]), self.bot)
            await self._process(update, row["kind"])
        return len(rows)

    def _authorized(self, update: Update) -> bool:
        user, chat = update.effective_user, update.effective_chat
        if user is None or chat is None:
            return False
        if update.callback_query is not None:
            msg = update.callback_query.message
            if msg is None or msg.chat.type != "private" or msg.chat.id != user.id:
                return False
        return user.id == self.authorized_user_id and chat.type == "private" and chat.id == user.id

    async def _process(self, update: Update, kind: str) -> str:
        uid = update.effective_user.id if update.effective_user else None
        chat = update.effective_chat
        if not self._authorized(update):
            admitted, suppressed = self.audit_sampler.admit(f"telegram:{uid}")
            if admitted:
                meta = {"chat_id": chat.id if chat else None, "chat_type": chat.type if chat else None}
                if suppressed:
                    meta["suppressed"] = suppressed
                self.db.audit(
                    f"telegram:{uid}",
                    f"telegram.{kind}",
                    "rejected",
                    entity=f"update:{update.update_id}",
                    metadata=meta,
                )
                log.warning("rejected update %s from user %s", update.update_id, uid)
            self.db.finish_update(update.update_id, "rejected")
            return "rejected"
        try:
            if update.callback_query is not None:
                await self._on_callback(update)
            elif update.message is not None and update.message.text:
                await self._on_message(update)
            elif update.message is not None and update.message.voice is not None:
                await self.files.on_voice(update)  # W17: a voice note is an instruction (transcribed first)
            elif update.message is not None and FilesDesk.is_upload(update.message):
                await self.files.on_upload(update)  # W10: a document/photo/video/audio to file
            self.db.finish_update(update.update_id, "processed")
            await self.flush_outbox()
            return "processed"
        except Exception as e:  # noqa: BLE001 - one bad update must not stop the gateway
            log.exception("update %s failed", update.update_id)
            self.db.finish_update(update.update_id, "failed")
            self.db.audit(
                f"telegram:{uid}",
                f"telegram.{kind}",
                "error",
                entity=f"update:{update.update_id}",
                metadata={"error": type(e).__name__},
            )
            return "failed"

    async def _on_job_repair(self, q) -> None:
        """Task 0102 (F3): JR.tap re-checks the answerer, private chat, hash and state."""
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        note, ok = JR.tap(
            self.db, self.service.cfg, uid, chat.id if chat else None, chat.type if chat else None, q.data
        )
        await self.bot.answer_callback_query(q.id, text=note[:190])
        if ok and msg is not None:
            try:  # drop the buttons so they are not pressed again (cosmetic, best effort)
                await self.bot.edit_message_reply_markup(chat.id, msg.message_id, reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
        await self.flush_outbox()

    async def _on_travel(self, q) -> None:
        """Task 0113 (S2): TRAVEL.tap re-checks the answerer, private chat, card hash and state."""
        msg = q.message
        chat = msg.chat if msg is not None else None
        uid = q.from_user.id if q.from_user else None
        note, ok = TRAVEL.tap(
            self.db, self.service.cfg, uid, chat.id if chat else None, chat.type if chat else None, q.data
        )
        await self.bot.answer_callback_query(q.id, text=note[:190])
        if ok and msg is not None:
            try:  # drop the buttons so they are not pressed again (cosmetic, best effort)
                await self.bot.edit_message_reply_markup(chat.id, msg.message_id, reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
        await self.flush_outbox()

    async def _on_callback(self, update: Update) -> None:
        """Approval buttons. The coordinator re-validates user, private chat, approval id, action
        hash, single use, expiry and branch tip; on Approve the merge runs right away (in a
        thread: harbor-merge is a blocking call), else on the next pipeline round."""
        q = update.callback_query
        self.db.audit(
            f"telegram:{q.from_user.id}",
            "telegram.callback_query",
            "accepted",
            entity=f"update:{update.update_id}",
        )
        if USAGE_MODEL.is_callback(q.data):  # task 0141: a /model button
            return await USAGE_MODEL.on_callback(self, update)
        if is_pick(q.data):  # WP4: a /projects button
            await self.projects.on_pick(q)
            return
        if incidents.is_callback(q.data):  # task 0015: an incident button
            await self.incidents.on_callback(update)
            return
        if self.files.is_callback(q.data):  # W10: a file card or /find /inbox button
            await self.files.on_callback(update)
            return
        if self.matter_files.is_callback(q.data):  # W21: [OK] / [Change] of a matter card's file row
            await self.matter_files.on_callback(update)
            return
        if self.channel.is_callback(q.data):  # task 0064: a button of a project program's question
            await self.channel.on_callback(update)
            return
        if self.asks.is_callback(q.data):  # task 0033: an Ask-the owner button
            await self.asks.on_callback(update)
            return
        if self.matters.is_callback(q.data):  # task 0047: a matter, job or [Undo] button
            await self.matters.on_callback(update)
            return
        if self.attention.is_callback(q.data):  # task 0083: attention feedback / instruction card
            await self.attention.on_callback(update)
            return
        if self.rules.is_callback(q.data):  # W22: a /rules [Remove] button
            await self.rules.on_callback(update)
            return
        if self.memory.is_callback(q.data):  # task 0078: a memory button or the backfill card
            await self.memory.on_callback(update)
            return
        if self.profile.is_callback(q.data):  # task 0070: a profile card's Approve/Reject/Undo
            await self.profile.on_callback(update)
            return
        if self.instructions.is_callback(q.data):  # task 0080 (A3): instruction cards and lists
            return await self.instructions.on_callback(update)
        if self.settings.is_callback(q.data):  # task 0081: a setting card's Approve/No/Undo
            await self.settings.on_callback(update)
            return
        if self.trackers.is_callback(q.data):  # task 0088 (A9): Ask card, [Wrong], tracker row
            return await self.trackers.on_callback(update)
        if self.failures.is_callback(q.data):  # task 0100 (F1): [Show details] [Retry] [Drop]
            return await self.failures.on_callback(update)
        if self.subscriptions.is_callback(q.data):  # task 0114 (S3): the subscriptions Ask card
            return await self.subscriptions.on_callback(update)
        if self.data_map.is_callback(q.data):  # task 0082 (A2b): data map card / shared question
            await self.data_map.on_callback(update)
            return
        if JR.is_callback(q.data):  # task 0102 (F3): a job repair card's [Apply] / [Keep as is]
            await self._on_job_repair(q)
            return
        if self.school.is_callback(q.data):  # task 0112 (S1): school brief approval card
            await self.school.on_callback(update)
            return
        if FAMILY_CARD.is_callback(q.data):  # task 0140 (WP9): a Family Folder question's answer
            return await FAMILY_CARD.on_callback(self, update)
        if TRAVEL.is_callback(q.data):  # task 0113 (S2): a trip's [Add to calendar] / [No thanks]
            await self._on_travel(q)
            return
        if self.engine.is_callback(q.data):  # task 0048: an engine [Undo] button
            await self.engine.on_callback(update)
            return
        if self.task_buttons.is_callback(q.data):  # task 0143: a plain task notice's buttons
            await self.task_buttons.on_callback(update)
            return
        if self.drafts.is_callback(q.data):  # task 0134 (WP5): a [Stop] button of a running turn
            await self.drafts.on_callback(update)
            return
        if (q.data or "").startswith(TOPIC_PICK_PREFIX):  # task 0021: a /topics button
            await self._on_topic_pick(q)
            return
        msg = q.message
        chat = msg.chat if msg is not None else None
        text, run = self.service.approval_callback(
            q.from_user.id, chat.id if chat else None, chat.type if chat else None, q.data
        )
        await self.bot.answer_callback_query(q.id, text=text[:190])
        if run:
            await self.flush_outbox()
            await asyncio.to_thread(self.service.advance_pipeline)

    async def _on_message(self, update: Update) -> None:
        """Task 0134 (WP5) wrapper: typed stop words stop the running turn here; a message that
        created a model task gets 👀 at once (removed when the reply goes out)."""
        if await self.drafts.on_stop_words(update):
            return
        await self._on_message_route(update)
        m = update.message
        t = self.db.task_for_update(update.update_id) if self.drafts.enabled() else None
        if t is not None and t["status"] not in TERMINAL_TASK_STATES:
            await self.drafts.seen(m.chat.id, m.message_id)
            self.drafts.track(int(t["task_id"]), m.chat.id, m.message_thread_id, m.message_id)

    async def _on_message_route(self, update: Update) -> None:
        m = update.message
        chat_id, thread_id, text = m.chat.id, m.message_thread_id, m.text.strip()
        parsed = command_word(text)
        if parsed is not None:
            word, rest = parsed
            cmd = word.split("@", 1)[0].lower()
            if cmd == "dev":  # creates a task: same idempotent, one-transaction path as chat
                project, _, objective = rest.strip().partition(" ")
                tid = self.service.submit_dev(
                    chat_id, thread_id, project.lower(), objective, update.update_id, m.message_id
                )
                await self._typing(chat_id, thread_id, tid)
                return
            if cmd == "local":  # creates a task too
                cls_word, _, body = rest.strip().partition(" ")
                tid = self.service.submit_local(
                    chat_id, thread_id, cls_word, body, update.update_id, m.message_id
                )
                await self._typing(chat_id, thread_id, tid)
                return
            if cmd == "projects":  # WP4: answers with a pick list (inline keyboard)
                await self.projects.on_command(chat_id, thread_id, m.message_id)
                return
            if cmd == "codable":  # task 0039: make this folder topic's folder a harbor repo
                actor = f"telegram:{int(m.from_user.id)}"
                self.service.onboard.command(chat_id, thread_id, rest, m.message_id, actor)
                await self.flush_outbox()
                return
            if cmd in MATTER_COMMANDS:  # task 0047: /matters /matter /jobs /job /watch /digest
                await self.matters.on_command(update, cmd, rest)
                return
            if cmd in self.agent_commands:  # '/mini <message>': that agent, from any topic
                await self._agent_command(update, cmd, rest.strip())
                return
            if cmd == "topics":  # task 0021: buttons that bring a topic back
                await self._topics_command(chat_id, thread_id, m.message_id)
                return
            if cmd in RULES_COMMANDS:  # W22: /rules
                await self.rules.on_command(update, rest)
                return
            if cmd in MEMORY_COMMANDS:  # task 0078: /memory
                await self.memory.on_command(update, rest)
                return
            if cmd in TRACKER_COMMANDS:  # task 0088 (A9): /trackers, /tracker <n>
                return await self.trackers.on_command(update, cmd, rest)
            if cmd in FAILURE_COMMANDS:  # task 0100 (F1): /failures, /failure <n>
                return await self.failures.on_command(update, cmd, rest)
            if cmd in SUBS.COMMANDS:  # task 0114 (S3): /subscriptions
                return await self.subscriptions.on_command(update, cmd, rest)
            if cmd in ACTION_COMMANDS:  # task 0115 (S4): /actions (gateway/actions_command.py)
                return await ActionsDesk(self).on_command(update, cmd, rest)
            if cmd in TX_CMD.COMMANDS:  # task 0108 (M2): /texts
                return await TX_CMD.TextsDesk(self).on_command(update, cmd, rest)
            if cmd in INSTRUCTION_COMMANDS:  # task 0080 (A3): /instructions
                return await self.instructions.on_command(update, rest)
            if cmd in PROFILE_COMMANDS:  # task 0070: /profile
                await self.profile.on_command(update, rest)
                return
            if cmd in SETTINGS_COMMANDS:  # task 0081: /settings
                await self.settings.on_command(update, rest)
                return
            if cmd in FILES_COMMANDS:  # W10: /find, /files, /inbox (harbor-files catalog)
                await self.files.on_command(cmd, rest.strip(), update)
                return
            if cmd in USAGE_MODEL.COMMANDS:  # task 0141: /usage, /model
                return await USAGE_MODEL.on_command(self, update, cmd, rest)
            if cmd == "selfheal":  # task 0021: open incidents, posted in the Selfheal topic
                await self._selfheal_command(chat_id, thread_id, m.message_id)
                return
            if cmd in COMMANDS:
                # the sender already passed the authorized-user check; attribute actions to it
                actor = f"telegram:{int(m.from_user.id)}"
                await self._command(cmd, rest.strip(), chat_id, thread_id, m.message_id, actor)
                return
            # an unknown '/word' never reaches a worker (Claude Code would run its own /command)
            cid, done = self._record_command(chat_id, thread_id, m.message_id, text)
            if not done:
                self.service.reply(
                    chat_id, thread_id, pilot_says(f"Unknown command /{cmd[:32]}, see /help."), cid
                )
            return
        if await FAMILY_CARD.on_message(self, update):  # task 0141: typed answer to a Family Folder card
            return
        if await self.matters.cards.on_message(update):  # task 0132 (WP3): replies bind to the card
            return
        if await self.attention.on_message(update):  # task 0083: reply to "What's wrong?" / "missed"
            return
        if await self.engine.on_message(update):  # task 0048: "handle this" opens a matter
            return
        if await self.files.on_message(update):  # W10: the subfolder for a file card
            return
        if await self.asks.on_message(update):  # task 0033: the answer to a pending question
            return
        if await self.channel.on_chat(update):  # task 0064: a project channel's topic (preamble)
            return
        if await self.matters.on_message(update):  # task 0047: Matters / matter topics: Shelly + context
            return
        if await self.incidents.on_message(update):  # Selfheal / incident topics: Shelly + context
            return
        tid = self.service.submit_chat(chat_id, thread_id, text, update.update_id, m.message_id)
        await self._typing(chat_id, thread_id, tid)

    async def _command(
        self, cmd: str, arg: str, chat_id: int, thread_id: int | None, message_id: int, actor: str
    ) -> None:
        s = self.service
        topic = s.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        cid = conv["conversation_id"]
        if self.db.inbound_message_exists(cid, message_id):
            return  # already answered before a crash (recovery replays the update)
        if cmd == "start":
            # network calls happen outside any transaction; ensure_topics is idempotent itself
            text = await self.ensure_topics(chat_id)
        elif cmd == "help":
            text = s.help_text(arg)
        elif cmd in ("status", "agents"):
            # the backup check lists HomeData: own thread + timeout, never on the event loop
            if arg.strip().lower() == "full":
                text = s.status_text(await s.local.backup_status_line())
            else:
                text = s.status_summary(await s.local.backup_status())
        elif cmd == "tasks":
            text = s.tasks_text(arg)
        elif cmd == "task":
            text = s.task_text(arg)
        elif cmd == "cancel":  # hidden alias of /stop <n>
            text = s.cancel_text(arg, actor)
        elif cmd == "stop":
            text = s.stop_text(chat_id, thread_id, actor, arg)
        elif cmd == "new":
            # the /new message itself is the boundary: recorded first, then the floors are set
            with self.db.tx():
                mid = self.db.add_message(cid, "in", "user", "/new", telegram_message_id=message_id)
                s.reply(chat_id, thread_id, s.new_conversation_text(chat_id, thread_id, mid, actor), cid)
            return
        elif cmd == "retry":
            text = s.retry_text(arg, actor, chat_id, thread_id)  # 0143c: no number = this topic
        elif cmd == "search":
            text = s.search_text(arg)
        elif cmd == "project":
            text = await self.ensure_project_topic(chat_id, arg.strip().lower())
        else:
            text = s.context_text(chat_id, thread_id)
        with self.db.tx():  # the command and its answer are recorded together or not at all
            self.db.add_message(
                cid, "in", "user", f"/{cmd} {arg}".strip()[:500], telegram_message_id=message_id
            )
            s.reply(chat_id, thread_id, text, cid)

    # ---- task 0021: agent commands, /topics, /selfheal ------------------------------------------

    def _record_command(self, chat_id: int, thread_id: int | None, message_id: int, text: str):
        """(conversation id, already answered?) for a command answered outside _command."""
        s = self.service
        topic = s.topic_for(chat_id, thread_id)
        cid = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)[
            "conversation_id"
        ]
        if self.db.inbound_message_exists(cid, message_id):
            return cid, True
        self.db.add_message(cid, "in", "user", text[:500], telegram_message_id=message_id)
        return cid, False

    async def _agent_command(self, update: Update, cmd: str, body: str) -> None:
        """'/mini <message>' = '@mini <message>' from any topic: a chat task for that agent, the
        reply in this topic. Without a message: a usage line."""
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        agent = self.agent_commands[cmd]
        if not body:
            cid, done = self._record_command(chat_id, thread_id, m.message_id, f"/{cmd}")
            if not done:
                p = registry.profile(agent)
                self.service.reply(
                    chat_id,
                    thread_id,
                    pilot_says(f"Usage: /{cmd} <message> sends the message to {p.display} ({p.machine})."),
                    cid,
                )
            return
        tid = self.service.submit_chat(chat_id, thread_id, body, update.update_id, m.message_id, agent=agent)
        await self._typing(chat_id, thread_id, tid)

    def _topic_rows(self, chat_id: int) -> list:
        """Every bot-managed topic, fixed ones first (TOPICS order, then Selfheal), then the rest."""
        order = {t.key: n for n, t in enumerate(TOPICS)}
        order[incidents.TOPIC_KEY] = len(order)
        rows = self.db.query("SELECT rowid AS rid, * FROM topic WHERE chat_id=?", (chat_id,))
        return sorted(rows, key=lambda r: (order.get(r["topic_key"], len(order) + 1), r["name"].lower()))

    async def _topics_command(self, chat_id: int, thread_id: int | None, message_id: int) -> None:
        cid, done = self._record_command(chat_id, thread_id, message_id, "/topics")
        if done:
            return
        rows = self._topic_rows(chat_id)
        if not rows:
            self.service.reply(
                chat_id, thread_id, pilot_says("No topics yet. Send /start to create them."), cid
            )
            return
        text = (
            "Topics. Tap one to bring it to the top (a closed topic is reopened, a deleted one is "
            "created again)."
        )
        if len(rows) > MAX_TOPIC_BUTTONS:
            text += f" Showing the first {MAX_TOPIC_BUTTONS} of {len(rows)}."
        markup = {
            "inline_keyboard": [
                [{"text": r["name"][:60], "callback_data": f"{TOPIC_PICK_PREFIX}{r['rid']}"}]
                for r in rows[:MAX_TOPIC_BUTTONS]
            ]
        }
        self.db.enqueue_outbound(
            chat_id, thread_id, pilot_says(text), cid, None, "coordinator", reply_markup=markup
        )

    async def _on_topic_pick(self, q) -> None:
        """A /topics button: post 'here' into that topic through the self-healing send, so a closed
        topic is reopened and a deleted one recreated (ids updated everywhere)."""
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        # the gateway already admitted only the authorized user in his private chat; re-checked
        # here because the button can create topics (same Telegram ID lock, defense in depth)
        if uid != self.authorized_user_id or msg is None or msg.chat.type != "private" or msg.chat.id != uid:
            self.db.audit(
                f"telegram:{uid}", "topics.callback", "refused", metadata={"data": str(q.data)[:40]}
            )
            await self.bot.answer_callback_query(q.id, text="Not allowed.")
            return
        raw = (q.data or "")[len(TOPIC_PICK_PREFIX) :]
        row = None
        if raw.isascii() and raw.isdigit():
            row = self.db.one("SELECT * FROM topic WHERE rowid=? AND chat_id=?", (int(raw), msg.chat.id))
        if row is None:
            await self.bot.answer_callback_query(q.id, text="That topic is gone. Send /topics again.")
            return
        try:
            _, used = await self.topics.send(
                msg.chat.id, row["message_thread_id"], pilot_says(f"{row['name']}: here."), force=True
            )
        except TelegramError as e:
            log.warning("/topics: could not post into %s: %s", row["name"], e)
            await self.bot.answer_callback_query(q.id, text="Telegram refused; try again.")
            return
        if used is None:
            note = f"Could not bring back {row['name']}; see the main chat."
        elif used != row["message_thread_id"]:
            note = f"{row['name']} was deleted; created it again."
        else:
            note = f"{row['name']} is at the top."
        self.db.audit(f"telegram:{int(uid)}", "topics.surface", "ok", entity=row["topic_key"][:100])
        await self.bot.answer_callback_query(q.id, text=note[:190])

    async def _selfheal_command(self, chat_id: int, thread_id: int | None, message_id: int) -> None:
        """Open/muted incidents, newest first. Telegram has no link that opens a topic of a private
        bot chat, so the list is posted inside the Selfheal topic (it moves to the top of the topic
        list) and this topic gets a one-line pointer."""
        cid, done = self._record_command(chat_id, thread_id, message_id, "/selfheal")
        if done:
            return
        rows = incidents.open_incidents(self.db, 10)
        if not rows:
            self.service.reply(chat_id, thread_id, pilot_says("No open incidents."), cid)
            return
        lines = [f"Open incidents ({len(rows)}{'+' if len(rows) == 10 else ''}), newest first:"]
        for inc in rows:
            lines.append(
                f"{incidents.icon(inc)} #{inc['incident_id']} {inc['service']}: {inc['title'][:80]} "
                f"(last {incidents._local(inc['last_seen'])}, {inc['count']}x)"
            )
        text = pilot_says("\n".join(lines))
        sh = self.db.topic_by_key(chat_id, incidents.TOPIC_KEY)
        if sh is None or sh["message_thread_id"] == thread_id:
            self.service.reply(chat_id, thread_id, text, cid)
            return
        sh_thread = sh["message_thread_id"]
        sh_conv = self.db.conversation_for(
            chat_id, sh_thread, incidents.TOPIC_KEY, sh["name"], sh["target_agent"]
        )
        self.service.reply(chat_id, sh_thread, text, sh_conv["conversation_id"])
        self.service.reply(
            chat_id,
            thread_id,
            pilot_says(f"Posted {len(rows)} open incident(s) in the {sh['name']} topic."),
            cid,
        )

    async def ensure_topics(self, chat_id: int) -> str:
        """Create the missing topics (createForumTopic) and store the mapping. Idempotent."""
        existing = {r["topic_key"] for r in self.db.topics(chat_id)}
        created = []
        for spec in TOPICS:
            if spec.key in existing:
                continue
            try:
                topic = await self.bot.create_forum_topic(chat_id=chat_id, name=spec.name)
            except TelegramError as e:
                self.db.audit(
                    "coordinator",
                    "telegram.create_topic",
                    "error",
                    entity=spec.key,
                    metadata={"error": str(e)[:200]},
                )
                return pilot_says(
                    f"Could not create the topic {spec.name}: {e}. "
                    "Check that topics are enabled for this bot in BotFather.",
                )
            self.db.save_topic(chat_id, spec.key, topic.message_thread_id, spec.name, spec.target)
            self.db.audit(
                "coordinator",
                "telegram.create_topic",
                "ok",
                entity=spec.key,
                metadata={"message_thread_id": topic.message_thread_id},
            )
            created.append(spec)
            intro = {"alerts": "Failures and approval requests show up here."}.get(
                spec.key, "Write here to talk to this conversation's agent. /help for commands."
            )
            self.service.reply(chat_id, topic.message_thread_id, pilot_says(f"{spec.name}: {intro}"))
        if created:
            return pilot_says(
                "Created topics: " + ", ".join(t.name for t in created) + ".\n" + self.service.help_text(),
            )
        return self.service.help_text()

    async def ensure_project_topic(self, chat_id: int, name: str) -> str:
        """/project <name>: the topic for a registered project (created once). Every message
        there becomes a development task on that project."""
        if not name or self.db.project(name) is None:
            names = ", ".join(p["name"] for p in self.db.projects()) or "none"
            return pilot_says(f"Usage: /project <name>. Registered projects: {names}.")
        key = PROJECT_PREFIX + name
        row = self.db.topic_by_key(chat_id, key)
        if row is not None:
            return pilot_says(f"The project topic for {name} exists (thread {row['message_thread_id']}).")
        title = f"Project: {name}"
        try:
            topic = await self.bot.create_forum_topic(chat_id=chat_id, name=title)
        except TelegramError as e:
            self.db.audit(
                "coordinator", "telegram.create_topic", "error", entity=key, metadata={"error": str(e)[:200]}
            )
            return pilot_says(f"Could not create the topic {title}: {e}.")
        self.db.save_topic(chat_id, key, topic.message_thread_id, title, None)
        self.db.audit(
            "coordinator",
            "telegram.create_topic",
            "ok",
            entity=key,
            metadata={"message_thread_id": topic.message_thread_id},
        )
        self.service.reply(
            chat_id,
            topic.message_thread_id,
            pilot_says(
                f"{title}: each message here is a development task on {name}, run in its own "
                "worktree and pushed as a task branch for review.",
            ),
        )
        return pilot_says(f"Created the topic {title}.")

    # ---- outbound --------------------------------------------------------------------------

    async def flush_outbox(self) -> int:
        """Deliver pending outbound rows. Safe to call concurrently: one flush at a time per
        process (asyncio.Lock), and every row is claimed atomically in SQLite before the first
        Bot API call, so no row is ever sent twice. Chunk progress is recorded after each chunk;
        a retry resumes at the first undelivered chunk."""
        clock = asyncio.get_running_loop()
        if clock.time() < self._send_not_before:
            return 0  # Telegram asked us to wait (429): the outbox loop retries after that
        async with self._flush_lock:
            self.db.release_outbound_claims(older_than_s=CLAIM_STALE_S)
            claim, rows = self.db.claim_outbound()
            sent = 0
            for n, row in enumerate(rows):
                try:
                    if await self._deliver(row, claim):
                        sent += 1
                        await self._after_sent(row)
                except RetryAfter as e:
                    self._flood_wait(e, row, rows[n + 1 :], claim, "retry after")
                    break
                except (BadRequest, Forbidden) as e:
                    final = row["attempts"] + 1 >= MAX_SEND_ATTEMPTS
                    if final:  # task 0143b: never drop silently; one plain-text resend first
                        try:
                            ok = await self._plain_fallback(row, claim)
                        except RetryAfter as e2:
                            # 0143f: flood control during the fallback waits exactly like the main
                            # path; the chunks already delivered are recorded and never resent
                            self._flood_wait(e2, row, rows[n + 1 :], claim, FALLBACK_MARK + "retry after")
                            break
                        except (NetworkError, TimedOut) as e2:
                            self.db.outbound_failed(
                                row["id"], f"{FALLBACK_MARK}{e2}"[:500], final=False, claim=claim
                            )
                            self._release_rest(rows[n + 1 :], claim)
                            break
                        if ok:
                            log.warning("send %s refused (%s); resent as plain text", row["id"], e)
                            sent += 1
                            await self._after_sent(row)
                            continue
                        if ok is None:  # claim lost mid-fallback: another flush owns the row
                            continue
                    self.db.outbound_failed(row["id"], str(e), final=final, claim=claim)
                    log.warning("send %s rejected by Telegram: %s", row["id"], e)
                except (NetworkError, TimedOut) as e:
                    self.db.outbound_failed(row["id"], str(e), final=False, claim=claim)
                    self._release_rest(rows[n + 1 :], claim)
                    break
                except BaseException:
                    self.db.outbound_failed(row["id"], "unexpected error", final=False, claim=claim)
                    self._release_rest(rows[n + 1 :], claim)
                    raise
            if self._typing_place:
                self._reap_typing()
            return sent

    def _flood_wait(self, e: RetryAfter, row, rest, claim: str, error: str) -> None:
        """Telegram's 429: the row stays pending (chunks_sent keeps what went out), the rest of the
        batch goes back unattempted, and no send happens before the wait is over. The wait is spent
        WITHOUT holding the flush lock; typing stays quiet meanwhile so it does not eat the budget."""
        clock = asyncio.get_running_loop()
        self.db.outbound_failed(row["id"], error, final=False, claim=claim)
        self._release_rest(rest, claim)
        wait = min(_retry_after_s(e, 5.0), 60.0)
        self._send_not_before = clock.time() + wait
        self._typing_quiet_until = max(self._typing_quiet_until, clock.time() + wait)

    async def _after_sent(self, row) -> None:
        """Cleanup once a row is delivered (formatted or plain-text fallback alike)."""
        # a worker's answer (or its "failed: ..." reply) ends the typing for that task;
        # coordinator notes such as "queued ..." do not
        if str(row["kind"] or "").startswith("agent:"):
            self.stop_typing(row["task_id"])
            await self.drafts.finish(row["task_id"])  # task 0134: 👀, [Stop], stream
        # review r2b minor 2: "Text card cancelled" went out; the card loses its buttons
        if row["kind"] == TEXT_CARD_CANCELLED and row["task_id"] is not None:
            await self.asks.strip_cancelled(int(row["task_id"]))

    def _ask_fallback_line(self, row) -> str:
        """0143f: an Ask card that went out as plain text has no buttons. One line says so and how
        to answer it, from what the ask code really accepts (ask.AskDesk.answer / AskTopic): a
        free-text question takes a message in its topic; a tap-only question (options, approvals,
        email and text cards) cannot be answered without the buttons, so it says what happens."""
        if row["kind"] != ASK_OUT_KIND or not row["reply_markup"]:
            return ""
        a = self.db.one("SELECT * FROM ask_request WHERE outbound_id=?", (int(row["id"]),))
        if a is None:
            return ""
        conv = self.db.one("SELECT * FROM conversation WHERE conversation_id=?", (a["conversation_id"],))
        if conv is not None and int(conv["message_thread_id"] or 0):
            where = f"the {conv['title']} topic"
        else:
            where = "the main chat"
        if a["free_text"]:
            return (
                "The buttons could not be shown. This question takes a written answer: send it as a "
                f"message in {where}."
            )
        return (
            "The buttons could not be shown, and this question needs a tap, so it cannot be answered "
            f"here. It will expire unanswered and the task stops; ask again in {where} if it still matters."
        )

    async def _plain_fallback(self, row, claim: str) -> bool | None:
        """Last resort for a row Telegram keeps rejecting (bad markup, bad buttons, a broken topic):
        the undelivered part as plain text, no parse mode, no buttons, in the main chat (no topic).

        0143f: the fallback walks the SAME chunks as `_deliver` (deterministic), from the first
        undelivered one (chunks_sent), each chunk as plain text, and records each one as it goes,
        so a 429 or network error mid-way (raised to the caller, which waits) resumes there and
        never resends a delivered chunk. True when everything went out, False when Telegram refuses
        the plain text too (or there is nothing to send), None when the claim was lost."""
        if not str(row["text"] or "").strip():
            return False
        done = int(row["chunks_sent"] or 0)
        chunks = await self._chunks_for(row, f"outbound {row['id']} (plain fallback)")
        resumed = str(row["last_error"] or "").startswith(FALLBACK_MARK)
        note = "" if resumed else "(sent as plain text: Telegram refused the formatted message)\n"
        tail = self._ask_fallback_line(row)
        last_id = row["telegram_message_id"]
        try:
            for idx in range(done, len(chunks)):
                chunk, is_html = chunks[idx]
                head = note if idx == done else ""
                text = head + (html_to_plain(chunk, limit=TELEGRAM_LIMIT - len(head)) if is_html else chunk)
                extra_line = None
                if tail and idx == len(chunks) - 1:
                    if len(text) + 2 + len(tail) <= TELEGRAM_LIMIT:
                        text = f"{text}\n\n{tail}"
                    else:
                        extra_line = tail
                msg = await self.bot.send_message(chat_id=row["chat_id"], text=text[:TELEGRAM_LIMIT])
                last_id = msg.message_id
                if not self.db.outbound_chunk_sent(row["id"], claim, idx + 1, last_id):
                    log.warning("outbound %s: claim lost in the plain fallback", row["id"])
                    return None
                if extra_line:  # best effort: the chunk itself is recorded; this line is not resent
                    try:
                        await self.bot.send_message(chat_id=row["chat_id"], text=extra_line)
                    except TelegramError as e:
                        log.warning("outbound %s: ask note not sent: %s", row["id"], type(e).__name__)
        except (BadRequest, Forbidden) as e:
            log.warning("send %s: plain-text fallback refused too: %s", row["id"], e)
            return False
        return self.db.outbound_sent(row["id"], last_id, claim=claim)

    async def _chunks_for(self, row, ref: str) -> list[tuple[str, bool]]:
        """The row's chunks, the same deterministic split every attempt (chunks_sent indexes it)."""
        if int(row["chunks_sent"] or 0) and "legacy_plain_split" in row.keys() and row["legacy_plain_split"]:
            # partly sent by the pre-0018 gateway (migration 0012): finish with ITS split, as plain
            # text, so chunks_sent keeps meaning the same thing and nothing is skipped or repeated
            return [(c, False) for c in _legacy_split_text(row["text"])]
        return await self._render(row["text"], ref)

    async def _render(self, text: str, ref: str) -> list[tuple[str, bool]]:
        """Stored text -> [(chunk, is_html)]. The conversion runs in a worker thread (a long
        message must not stall the event loop). If the converter raises, for ANY reason, the raw
        text goes out as plain chunks instead: a converter bug must never block the outbox. Both
        paths are deterministic, so a retry resumes at the same chunk index (chunks_sent)."""
        try:
            return [(c, True) for c in await asyncio.to_thread(render_chunks, text)]
        except Exception:  # noqa: BLE001 - any converter bug: degrade to plain text, never stall
            log.exception("send %s: HTML conversion failed; sending as plain text", ref)
            return [(c, False) for c in split_text(text)]

    async def send_formatted(
        self, chat_id: int, text: str, message_thread_id: int | None = None, reply_markup=None
    ):
        """Send a markdown/plain text outside the outbox (direct sends): converted to Telegram
        HTML, split, plain-text fallback per chunk. Returns the last Message. Errors other than
        an HTML parse error propagate unchanged (callers rely on e.g. "thread not found")."""
        chunks = await self._render(text, "direct")
        msg = None
        for idx, (chunk, is_html) in enumerate(chunks):
            last = idx == len(chunks) - 1
            extra = {"reply_markup": reply_markup} if reply_markup is not None and last else {}
            msg = await self._send_chunk(chat_id, message_thread_id, chunk, extra, "direct", is_html)
        return msg

    async def _send_chunk(
        self, chat_id: int, thread_id: int | None, chunk: str, extra: dict, ref: str, is_html: bool = True
    ):
        """One chunk = exactly ONE Telegram message (the outbox counts chunks_sent per message).
        HTML goes with parse_mode=HTML; if Telegram refuses it (400 can't parse entities), the
        same chunk goes out again as plain text (tags removed, entities decoded, link URLs added
        only while they fit in one message). Any other error propagates."""
        if not is_html:
            return await self.bot.send_message(
                chat_id=chat_id, text=chunk, message_thread_id=thread_id, **extra
            )
        try:
            return await self.bot.send_message(
                chat_id=chat_id, text=chunk, message_thread_id=thread_id, parse_mode=PARSE_MODE, **extra
            )
        except BadRequest as e:
            if not is_parse_error(e):
                raise
            log.warning("send %s: Telegram refused the HTML (%s); resending as plain text", ref, e)
        plain = html_to_plain(chunk, limit=TELEGRAM_LIMIT)
        return await self.bot.send_message(chat_id=chat_id, text=plain, message_thread_id=thread_id, **extra)

    async def edit_formatted(self, chat_id: int, message_id: int, text: str, reply_markup=None):
        """editMessageText with the same conversion and fallback. An edit is one message, so only
        the first chunk is used (callers edit short texts)."""
        chunk, is_html = (await self._render(text, f"edit {message_id}"))[0]
        if is_html:
            try:
                return await self.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=chunk,
                    parse_mode=PARSE_MODE,
                    reply_markup=reply_markup,
                )
            except BadRequest as e:
                if not is_parse_error(e):
                    raise
                log.warning("edit %s: Telegram refused the HTML (%s); editing as plain text", message_id, e)
            chunk = html_to_plain(chunk, limit=TELEGRAM_LIMIT)
        return await self.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=chunk, reply_markup=reply_markup
        )

    async def _deliver(self, row, claim: str) -> bool:
        if row["kind"] == "voice":  # task 0137 (WP8): a voice-note reply (gateway/voice_reply.py)
            return await self.files.voice_out(row, claim)
        ref = f"outbound {row['id']}"
        done = int(row["chunks_sent"] or 0)
        chunks = await self._chunks_for(row, ref)
        last_id = row["telegram_message_id"]
        markup = None
        if "reply_markup" in row.keys() and row["reply_markup"]:
            markup = InlineKeyboardMarkup.de_json(json.loads(row["reply_markup"]), self.bot)
        thread = row["message_thread_id"]
        if thread is not None and self.topics.moved_to(row["chat_id"], thread) is not None:
            # claimed in this batch before an earlier row moved its topic: follow the move
            thread = self.topics.moved_to(row["chat_id"], thread)
            self.db.set_outbound_thread(row["id"], thread)
        if thread is not None and self.topics.blocked(row["chat_id"], thread):
            # the topic's breaker is tripped: straight to the main chat (note once per window)
            thread = await self._heal_row(row, thread, None)
        repaired = False  # at most one topic repair per row per flush: never a loop
        for idx in range(done, len(chunks)):
            extra = {"reply_markup": markup} if markup is not None and idx == len(chunks) - 1 else {}
            chunk, is_html = chunks[idx]
            if idx == 0:  # task 0134 (WP5 edit fallback): the first chunk replaces the placeholder
                msg = await self.drafts.deliver_first_chunk(row, chunk, extra, is_html)
                if msg is not None:
                    last_id = msg.message_id
                    if not self.db.outbound_chunk_sent(row["id"], claim, idx + 1, last_id):
                        return False
                    continue
            try:
                msg = await self._send_chunk(row["chat_id"], thread, chunk, extra, ref, is_html)
            except BadRequest as e:
                kind = topic_error(e)
                if kind is None or thread is None or repaired:
                    raise
                repaired = True
                try:
                    thread = await self._heal_row(row, thread, kind)
                except TelegramError as e3:
                    # createForumTopic/reopen hit the network: keep the row pending for the outbox
                    # retry (the flush counts an attempt); only the last attempt goes to main chat
                    if (
                        not transient(e3)
                        or isinstance(e3, RetryAfter)
                        or row["attempts"] + 1 < MAX_SEND_ATTEMPTS
                    ):
                        raise
                    thread = await self._heal_row(row, thread, None)
                try:
                    msg = await self._send_chunk(row["chat_id"], thread, chunk, extra, ref, is_html)
                except BadRequest as e2:
                    if topic_error(e2) is None or thread is None:
                        raise
                    # the repaired topic still refuses: trip its breaker (no recreate per message)
                    # and use the main chat, with a note (never lost)
                    self.topics.trip_thread(row["chat_id"], thread)
                    thread = await self._heal_row(row, thread, None)
                    msg = await self._send_chunk(row["chat_id"], thread, chunk, extra, ref, is_html)
            last_id = msg.message_id
            if not self.db.outbound_chunk_sent(row["id"], claim, idx + 1, last_id):
                log.warning("outbound %s: claim lost after chunk %d; stopping", row["id"], idx + 1)
                return False
        return self.db.outbound_sent(row["id"], last_id, claim=claim)

    async def _heal_row(self, row, thread: int, kind: str | None) -> int | None:
        """The topic of an outbox row is closed or deleted (task 0021): reopen or recreate it (all
        stored ids follow), else send to the main chat with a note. The row keeps the thread it
        ends up with, so a retry resumes in the same place."""
        name = self.topics.topic_name(row["chat_id"], thread)
        key = self.topics._key(row["chat_id"], thread)
        new = await self.topics.repair(row["chat_id"], thread, kind) if kind is not None else None
        if new is None:
            await self.topics.fallback_note(row["chat_id"], name, key)
        self.db.set_outbound_thread(row["id"], new)
        return new

    def _release_rest(self, rows, claim: str) -> None:
        # not attempted in this flush: back to pending without counting an attempt
        self.db.release_outbound([r["id"] for r in rows], claim)

    def reset_outbox_claims(self) -> int:
        """At process start, before any flush: claims left by a previous process are stale."""
        return self.db.release_outbound_claims()

    async def outbox_loop(self, stop: asyncio.Event, interval: float = 1.0) -> None:
        try:
            while not stop.is_set():
                try:
                    await self.flush_outbox()
                except Exception:  # noqa: BLE001
                    log.exception("outbox flush failed")
                try:
                    await asyncio.wait_for(stop.wait(), interval)
                except TimeoutError:
                    pass
        finally:  # coordinator stop (or this loop cancelled): no typing loop outlives it
            await self.stop_all_typing()

    async def poll_loop(self, stop: asyncio.Event) -> None:
        await self.recover()
        offset = self.db.next_update_offset()
        backoff = 1.0
        while not stop.is_set():
            try:
                updates = await self.bot.get_updates(
                    offset=offset,
                    timeout=self.poll_timeout_s,
                    # task 0134 (WP5): the draft's stop control (read from the raw update)
                    allowed_updates=["message", "callback_query", STOP_UPDATE_FIELD],
                )
                backoff = 1.0
            except Conflict:
                log.error("another getUpdates poller is using this bot token; retrying in 30s")
                await _sleep_or_stop(stop, 30)
                continue
            except (NetworkError, TimedOut) as e:
                log.warning("getUpdates failed (%s); retrying in %.0fs", type(e).__name__, backoff)
                await _sleep_or_stop(stop, backoff)
                backoff = min(backoff * 2, 60)
                continue
            for u in updates:
                offset = u.update_id + 1
                await self.handle_update(u)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass
