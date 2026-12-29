"""Telegram side of the file pipeline (W10, the design notes, OPERATIONS 20).

The personal bot is one *caller* of `harbor-files`. This module:

- takes a document, photo, video or audio file the owner sends (any topic), downloads it from
  Telegram to the internal disk and drops a hand-off in the spool (coordinator.files_handoff);
  the service lands, classifies and files it on its own schedule;
- shows ONE card per file and edits it as the file moves (receipt -> proposal -> filed), from the
  events harbor-files writes back to `spool/files-out/<caller>/`;
- handles the card's buttons: [Yes] [Change] [Not now]; [Change] -> three likely categories,
  [Other...] (all), then an optional subfolder as a text reply; after a change, "Always do this
  for ...?" [Always] [Just this one]; [Approve] / [Use another] for a new top-level category;
- answers `/find`, `/files`, `/inbox`, with [Send] / [Details] / [Open] buttons.

Rules kept here:
- Buttons act only for the authorized user in his private chat: the gateway admits nobody else,
  and every callback is re-checked here (same Telegram ID lock, defense in depth).
- harbor-files may be down or not installed (W11): an upload is still saved and handed off (the
  spool works without the service) and the card says it will be processed later. Every API call
  has a short timeout; nothing here waits on the service or blocks the event loop (disk work
  runs in threads). Events are applied when they arrive, in any order (a card never goes back
  to an earlier stage).
- [Always] creates a row in the one `rule` table (Q5, W22) through coordinator.rule_requests
  (audit row `rule.request`; the spool only if the insert fails); the card names the rule.
- In a project topic the default category is `projects/<slug>` (FP 9): offered as its own button.
- Scope: every upload from this bot is `personal` (a project topic's files are filed under
  `personal` in `projects/<slug>`; the `project:*` scopes are kept for project-scoped callers).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.error import BadRequest, TelegramError

from agent_harbor.agents import pilot_says
from agent_harbor.coordinator.files_client import FilesClient, FilesRefused, FilesUnavailable
from agent_harbor.coordinator.files_handoff import (
    TELEGRAM_DOWNLOAD_MAX,
    CardStore,
    FilesSettings,
    display_name,
    event_age_s,
    finish_event,
    handoff_id,
    human_size,
    name_pattern,
    payload_path,
    pending_events,
    read_event,
    remove_quietly,
    slug,
    write_handoff,
)
from agent_harbor.coordinator.rule_requests import RuleRequests
from agent_harbor.gateway import photo_chat, voice_notes, voice_reply

log = logging.getLogger("agent_harbor.gateway.files")

FILES_COMMANDS = ("find", "files", "inbox", "reprocess")  # W18: /reprocess <file id>
CB_PREFIX = "fp:"
SCOPE = "personal"
PROJECT_CATEGORY = "projects"
# ops in callback data `fp:<op>:<file_id>[:<arg>]` (Telegram allows 64 bytes)
OPS = (
    frozenset({"y", "c", "o", "k", "s", "p", "n", "b", "a", "j", "ap", "ua", "x", "d", "i"})
    | voice_notes.VOICE_OPS
)
# a card never moves back to an earlier stage when events arrive out of order
RANK = {
    "landed": 1,
    "drive_not_responding": 1,
    "audio_waiting": 1,  # W17
    "audio_question": 1,  # W17
    "transcript": 2,  # W17: a voice note's text (a "save this" proposal may follow at the same rank)
    "proposal": 2,
    "needs_category_approval": 2,
    "filed": 3,
    "rejected": 3,
    "failed": 3,
    "duplicate": 3,
    "held": 3,  # W18: kept in the inbox until the encryption key exists
    "reprocessed": 3,  # W18: a filed file was read again (shown on its filed card)
}
ORPHAN_AFTER_S = 600  # an event with no card after this long gets a new message in the main chat
SUBFOLDER_WAIT_S = 600  # a plain one-word message counts as the subfolder only this long
DOWNLOAD_TIMEOUT_S = 120.0
TICK_S = 3.0
PRUNE_EVERY_S = 3600.0
TOP_ALTERNATIVES = 3
FIND_LIMIT = 5
_YEAR = re.compile(r"^(19|20)[0-9]{2}$")
_KIND = re.compile(r"^[a-z0-9]{1,10}$")
_CATEGORY = re.compile(r"^[a-z][a-z-]{1,30}$")
_SUBJECT = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# common likely categories when a verdict gives no alternatives (FP decision 2 order)
FALLBACK_ORDER = (
    "finance",
    "home",
    "health",
    "family",
    "work",
    "travel",
    "identity",
    "learning",
    "projects",
    "media",
    "notes",
    "other",
)


def project_slug(topic_key: str | None) -> str | None:
    """`projects/<slug>` default for a project topic: `project:<name>` (registered git project)
    or `projdir:<machine>:<name>` (a /projects folder topic)."""
    key = topic_key or ""
    if key.startswith("project:"):
        name = key[len("project:") :]
    elif key.startswith("projdir:"):
        name = key.split(":", 2)[-1]
    else:
        return None
    return slug(name) or None


def library_dir(path: str | None) -> str:
    """'agent-harbor/personal/library/finance/chase-bank/2026/x.pdf' -> 'finance/chase-bank/2026'."""
    p = path or ""
    if "/library/" in p:
        p = p.split("/library/", 1)[1]
    return p.rsplit("/", 1)[0] if "/" in p else p


def proposed_dir(prop: dict) -> str:
    year = (prop.get("doc_date") or time.strftime("%Y"))[:4]
    parts = [prop.get("category") or "?", prop.get("subject") or "", year]
    return "/".join(x for x in parts if x)


def parse_find(arg: str) -> tuple[str, dict]:
    """'/find chase in:finance type:pdf 2025' -> ('chase', {'category': 'finance', 'kind': 'pdf',
    'year': '2025'}). Filter values with a wrong shape are dropped (never sent)."""
    words, filters = [], {}
    for tok in (arg or "").split():
        low = tok.lower()
        if low.startswith("in:") and _CATEGORY.match(low[3:]):
            filters["category"] = low[3:]
        elif low.startswith("type:") and _KIND.match(low[5:]):
            filters["kind"] = low[5:]
        elif _YEAR.match(low):
            filters["year"] = low
        else:
            words.append(tok)
    return " ".join(words)[:200], filters


def _btn(text: str, data: str) -> dict:
    return {"text": text[:60], "callback_data": data[:64]}


def _kb(rows: list[list[dict]]) -> dict | None:
    rows = [r for r in rows if r]
    return {"inline_keyboard": rows} if rows else None


def render(card: dict) -> tuple[str, dict | None]:
    """The card's text and buttons for its current state. Pure: tests call it directly."""
    name = display_name(card.get("name") or "file")
    size = human_size(card.get("size"))
    fid = card.get("file_id")
    proj = card.get("project")
    kind = card.get("kind") or "received"
    head = f"Saved {name} ({size})."
    rows: list[list[dict]] = []

    if card.get("pending") and fid:  # a category was picked, waiting for an optional subfolder
        cat = card["pending"]["category"]
        text = (
            f"{name}: file in {cat}. Reply to this message with a subfolder (lowercase words with "
            "hyphens, like chase-bank), or tap No subfolder."
        )
        return pilot_says(text), _kb([[_btn("No subfolder", f"fp:s:{fid}"), _btn("Back", f"fp:b:{fid}")]])

    audio_view = voice_notes.render_audio(card)  # W17: voice notes, "song or speech?", transcriber down
    if audio_view is not None:
        return audio_view

    if kind == "received":
        if card.get("service") == "down":
            text = f"{head} The file service is not running right now; it will be processed later."
        else:
            text = f"{head} Reading it..."
    elif kind == "drive_not_responding":
        text = f"{head} The storage drive is not responding; it will be filed when it is back."
    elif kind == "landed":
        text = f"{head} Reading it..."
        if fid:
            rows.append([_btn("Choose a folder", f"fp:c:{fid}")])
    elif kind == "proposal":
        prop = card.get("proposed") or {}
        title = display_name(prop.get("title") or card.get("name") or "This file")
        tags = ", ".join(prop.get("tags") or [])
        conf = prop.get("confidence")
        text = f"{title}. File in {proposed_dir(prop)}?"
        if tags:
            text += f" Tags: {tags}."
        by = str(card.get("by") or "")
        if by.startswith("rule:"):  # W22: a rule made the proposal (no model)
            text += f" (your rule {by[5:]})"
        elif conf is not None:
            text += f" Confidence {float(conf):.2f}."
        rows.append(
            [_btn("Yes", f"fp:y:{fid}"), _btn("Change", f"fp:c:{fid}"), _btn("Not now", f"fp:n:{fid}")]
        )
    elif kind == "needs_category_approval":
        prop = card.get("proposed") or {}
        cat = prop.get("category") or "?"
        text = f"Nothing fits {name}. Create top-level category '{cat}'?"
        rows.append([_btn("Approve", f"fp:ap:{fid}"), _btn("Use another", f"fp:ua:{fid}")])
    elif kind == "later":
        text = f"{name}: left in your inbox. /inbox shows it."
        rows.append([_btn("Choose a folder", f"fp:c:{fid}")])
    elif kind == "filing":
        text = f"{name}: filing..."
    elif kind == "filed":
        where = library_dir(card.get("path")) or card.get("category") or "the library"
        title = display_name(card.get("title") or card.get("name") or "file")
        text = f"Filed {title} in {where}."
        if card.get("encrypted"):
            text += " Encrypted."
        if card.get("auto"):
            text += " Filed automatically (it will be in the daily digest)."
    elif kind == "held":
        text = (
            f"{name}: kept in your inbox, not filed. It must be encrypted and the encryption key is not"
            " set up yet; it is filed encrypted as soon as the key is there."
        )
    elif kind == "duplicate":
        dup = card.get("dup") or {}
        if dup.get("status") == "filed":
            day = (dup.get("filed_at") or "")[:10] or "earlier"
            text = f"Already filed on {day} in {library_dir(dup.get('path')) or dup.get('category') or '?'}."
            if fid:
                rows.append([_btn("Open", f"fp:x:{fid}")])
        else:
            text = (
                f"{name}: already received earlier (it is {dup.get('status') or 'waiting'}). /inbox shows it."
            )
    elif kind == "rejected":
        text = f"{name}: not filed; moved to the trash (kept 30 days)."
    elif kind == "failed":
        text = f"Could not process {name}: {str(card.get('error') or 'unknown error')[:200]}."
    else:
        text = head

    if proj and fid and kind in ("landed", "proposal", "later"):
        cat = (card.get("proposed") or {}).get("category")
        if kind != "proposal" or cat != PROJECT_CATEGORY:
            rows.append([_btn(f"File in {PROJECT_CATEGORY}/{proj}", f"fp:p:{fid}")])

    rq = card.get("rule_q")
    if rq and kind in ("filed", "filing"):
        if card.get("rule") == "saved" and card.get("rule_id"):  # W22: the rule exists now
            text += f"\nSaved as rule {card['rule_id']}: {rq['plain']}. /rules lists and removes rules."
        elif card.get("rule") == "saved":  # the insert failed and the request waits in the spool
            text += f"\nSaved as a rule request: {rq['plain']}. It starts applying within a minute."
        elif card.get("rule") is None:
            text += f"\nAlways do this for {rq['plain_condition']}?"
            rows.append([_btn("Always", f"fp:a:{fid}"), _btn("Just this one", f"fp:j:{fid}")])
    if card.get("note"):
        text += f"\n{card['note']}"
    return pilot_says(text), _kb(rows)


def count_rule_hit(db, rule_id: int) -> None:
    """W22: harbor-files cannot write agent.sqlite (read-only lookup); the coordinator counts a
    files rule's hit when it shows the proposal the rule made. Best effort."""
    try:
        with db.tx() as c:
            c.execute(
                "UPDATE rule SET hits = hits + 1, last_hit_at=? WHERE rule_id=? AND domain='files'",
                (db.now(), int(rule_id)),
            )
    except Exception:  # noqa: BLE001 - a hit count must never break a file card
        log.exception("could not count a hit of rule %s", rule_id)


def rule_question(card: dict, file_row: dict | None, category: str, subject: str | None, caller: str) -> dict:
    """The [Always] proposal after a change: condition from the file's own facts (name pattern,
    type, the project topic), never from model text. Shown in plain words."""
    like, ext = name_pattern((file_row or {}).get("original_name") or card.get("name") or "")
    ext = (file_row or {}).get("ext") or ext
    cond: dict = {"caller": caller}
    words = []
    if card.get("project") and card.get("thread_id") is not None:
        cond["topic_id"] = str(card["thread_id"])
        words.append(f"files sent in the {card['project']} topic")
    elif like:
        cond["name_like"] = like
        words.append(f"files named like {like}" + (f".{ext}" if ext else ""))
    if ext:
        cond["ext"] = ext
        if not words:
            words.append(f"{ext.upper()} files")
    if not words:
        words.append("files like this one")
    action = {"category": category}
    if subject:
        action["subject"] = subject
    dest = category + (f"/{subject}" if subject else "")
    return {
        "condition": cond,
        "action": action,
        "plain_condition": words[0],
        "plain": f"{words[0]} go to {dest}",
    }


class FilesDesk:
    def __init__(self, gateway, settings: FilesSettings | None = None, client: FilesClient | None = None):
        self.gw = gateway
        self._lock = asyncio.Lock()  # card store + spool: one change at a time
        self._last_prune = 0.0
        self._todo: list[str] = []  # W17: voice transcripts to hand to the agent (outside the lock)
        self.configure(settings or FilesSettings(home=gateway.service.cfg.home), client)

    def configure(self, settings: FilesSettings, client: FilesClient | None = None) -> None:
        """Called by coordinator.main with the caller token from secrets.env (task W10)."""
        self.settings = settings
        self.client = client or FilesClient(settings.base_url, settings.token)
        self.store = CardStore(settings.card_store)
        self.rules = RuleRequests.for_home(self.db, settings.home)

    @property
    def service(self):
        return self.gw.service

    @property
    def db(self):
        return self.gw.service.db

    @property
    def chat_id(self) -> int:
        return int(self.gw.authorized_user_id)

    async def _loaded(self) -> None:
        if not self.store.loaded:
            await asyncio.to_thread(self.store.load)

    async def _save(self) -> None:
        await asyncio.to_thread(self.store.save)

    # ---- uploads -------------------------------------------------------------------------------

    @staticmethod
    def upload_of(m) -> dict | None:
        """What to download from a message, or None (text, voice notes: not a file to archive)."""
        if m is None:
            return None
        when = m.date.strftime("%Y-%m-%d_%H%M%S") if getattr(m, "date", None) else "upload"
        if m.document is not None:
            d = m.document
            return {"tg_file": d.file_id, "name": d.file_name or f"document-{when}", "size": d.file_size}
        if m.photo:
            p = m.photo[-1]  # the largest size Telegram kept
            return {"tg_file": p.file_id, "name": f"photo-{when}.jpg", "size": p.file_size}
        if m.video is not None:
            v = m.video
            return {"tg_file": v.file_id, "name": v.file_name or f"video-{when}.mp4", "size": v.file_size}
        if m.audio is not None:
            a = m.audio
            return {"tg_file": a.file_id, "name": a.file_name or f"audio-{when}.mp3", "size": a.file_size}
        return None  # voice notes are instructions, not archive (FP decision 10, W17)

    @classmethod
    def is_upload(cls, m) -> bool:
        return cls.upload_of(m) is not None

    async def download(self, tg_file: str, dest: Path) -> None:
        """Telegram -> internal disk (`.part` then rename). Separate method so tests stub it."""
        f = await self.gw.bot.get_file(tg_file)
        part = dest.with_name(dest.name + ".part")
        await asyncio.wait_for(f.download_to_drive(custom_path=part), DOWNLOAD_TIMEOUT_S)
        await asyncio.to_thread(part.replace, dest)

    async def on_upload(self, update) -> None:
        m = update.message
        up = self.upload_of(m)
        chat_id, thread_id = m.chat.id, m.message_thread_id
        topic = self.service.topic_for(chat_id, thread_id)
        conv = self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)
        cid = int(conv["conversation_id"])
        if self.db.inbound_message_exists(cid, m.message_id):
            return  # handled before a crash (recovery replays the update)
        name = up["name"][:255]
        shown = display_name(name)
        if up["size"] is not None and up["size"] > TELEGRAM_DOWNLOAD_MAX:
            with self.db.tx():
                self.db.add_message(
                    cid, "in", "user", f"[file] {name}"[:500], telegram_message_id=m.message_id
                )
                self.service.reply(
                    chat_id,
                    thread_id,
                    pilot_says(
                        f"{shown} is {human_size(up['size'])}; a bot can only download files up to "
                        "20 MB from Telegram. Not saved."
                    ),
                    cid,
                )
            return
        hid = handoff_id(update.update_id)
        dest = payload_path(self.settings, hid, name)
        try:
            await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True, mode=0o700)
            await self.download(up["tg_file"], dest)
        except (TelegramError, OSError, TimeoutError) as e:
            log.warning("file %s: download failed: %s", hid, type(e).__name__)
            await asyncio.to_thread(remove_quietly, dest.with_name(dest.name + ".part"))
            with self.db.tx():
                self.db.add_message(
                    cid, "in", "user", f"[file] {name}"[:500], telegram_message_id=m.message_id
                )
                self.service.reply(
                    chat_id,
                    thread_id,
                    pilot_says(
                        f"Could not download {shown} from Telegram ({type(e).__name__}). Send it again."
                    ),
                    cid,
                )
            return
        # task 0137 (WP8): a photo outside the file-only topics is also a chat turn (photo attached);
        # never raises, and the filing below runs exactly as before
        await photo_chat.submit(self, update, topic, dest)
        size = up["size"] if up["size"] is not None else (await asyncio.to_thread(dest.stat)).st_size
        source = {
            "channel": "telegram",
            "bot": "personal",
            "chat_id": chat_id,
            "topic_id": thread_id,
            "message_id": m.message_id,
            "sender_id": m.from_user.id if m.from_user else None,
            "caption": (m.caption or None),
            "received_at": m.date.strftime("%Y-%m-%dT%H:%M:%SZ") if m.date else None,
            "original_name": name,
        }
        health = await self.client.health()  # 2 s at most; None = not running (yet)
        proj = project_slug(topic.key)
        await self._loaded()
        async with self._lock:
            # the hand-off works whether or not harbor-files runs: it reads the spool when it starts
            await asyncio.to_thread(write_handoff, self.settings, hid, dest, SCOPE, source)
            card = {
                "hid": hid,
                "chat_id": chat_id,
                "thread_id": thread_id,
                "name": name,
                "size": size,
                "kind": "received",
                "rank": 0,
                "service": "up" if health else "down",
                "project": proj,
                "file_id": None,
                "msg_id": None,
            }
            text, markup = render(card)
            with self.db.tx():  # the upload and its card are recorded together or not at all
                self.db.add_message(
                    cid, "in", "user", f"[file] {name}"[:500], telegram_message_id=m.message_id
                )
                card["outbound_id"] = self.db.enqueue_outbound(
                    chat_id, thread_id, text, cid, None, "coordinator", reply_markup=markup
                )
            self.store.put(hid, card)
            await self._save()
        self.db.audit(
            f"telegram:{int(m.from_user.id)}" if m.from_user else "telegram",
            "files.upload",
            "ok",
            entity=hid,
            metadata={"size": size, "service": card["service"], "project": proj},
        )

    # ---- voice notes (W17) ---------------------------------------------------------------------

    async def on_voice(self, update) -> None:
        """A voice note: download it, hand it to harbor-files as an *instruction* and show one card.
        The message itself is recorded in the conversation only when its transcript comes back
        (as the text the agent gets), so the replayed text is not taken for a duplicate."""
        m = update.message
        v = voice_notes.voice_of(m)
        chat_id, thread_id = m.chat.id, m.message_thread_id
        hid = handoff_id(update.update_id)
        await self._loaded()
        if self.store.get(hid) is not None:
            return  # handled before a crash (recovery replays the update)
        topic = self.service.topic_for(chat_id, thread_id)
        cid = int(
            self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)[
                "conversation_id"
            ]
        )
        if v["size"] is not None and v["size"] > TELEGRAM_DOWNLOAD_MAX:
            self.service.reply(
                chat_id,
                thread_id,
                pilot_says(
                    "This voice note is over 20 MB, the most a bot can download. Not saved; type it instead."
                ),
                cid,
            )
            return
        dest = payload_path(self.settings, hid, v["name"])
        try:
            await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True, mode=0o700)
            await self.download(v["tg_file"], dest)
        except (TelegramError, OSError, TimeoutError) as e:
            log.warning("voice %s: download failed: %s", hid, type(e).__name__)
            await asyncio.to_thread(remove_quietly, dest.with_name(dest.name + ".part"))
            self.service.reply(
                chat_id,
                thread_id,
                pilot_says(
                    f"Could not download the voice note from Telegram ({type(e).__name__}). Send it again."
                ),
                cid,
            )
            return
        size = v["size"] if v["size"] is not None else (await asyncio.to_thread(dest.stat)).st_size
        source = {
            "channel": "telegram",
            "bot": "personal",
            "chat_id": chat_id,
            "topic_id": thread_id,
            "message_id": m.message_id,
            "sender_id": m.from_user.id if m.from_user else None,
            "caption": (m.caption or None),
            "received_at": m.date.strftime("%Y-%m-%dT%H:%M:%SZ") if m.date else None,
            "original_name": v["name"],
        }
        health = await self.client.health()
        async with self._lock:
            await asyncio.to_thread(write_handoff, self.settings, hid, dest, SCOPE, source, "instruction")
            card = {
                "hid": hid,
                "chat_id": chat_id,
                "thread_id": thread_id,
                "name": v["name"],
                "size": size,
                "kind": "received",
                "rank": 0,
                "service": "up" if health else "down",
                "project": None,  # a voice note is not filed by default: no project button
                "file_id": None,
                "msg_id": None,
                "voice": True,
                "duration": v["duration"],
                "update_id": update.update_id,
                "msg": voice_notes.message_stub(m),
                "forwarded": bool(v.get("forwarded")),  # review fix wave B (3): ask before acting
            }
            text, markup = render(card)
            card["outbound_id"] = self.db.enqueue_outbound(
                chat_id, thread_id, text, cid, None, "coordinator", reply_markup=markup
            )
            self.store.put(hid, card)
            await self._save()
        self.db.audit(
            f"telegram:{int(m.from_user.id)}" if m.from_user else "telegram",
            "files.voice",
            "ok",
            entity=hid,
            metadata={"size": size, "duration": v["duration"], "service": card["service"]},
        )

    async def _run_todo(self) -> None:
        """Hand fresh voice transcripts to the gateway as typed text. Runs OUTSIDE self._lock: the
        text path may come back into this desk (e.g. a subfolder reply) and the lock is not
        re-entrant. The card was marked `sent` and saved before, so a crash never sends twice."""
        todo, self._todo = self._todo, []
        for hid in todo:
            card = self.store.get(hid)
            if card is None:
                continue
            upd = voice_notes.instruction_update(card, card.get("transcript") or "", self.gw.bot)
            ok = False
            if upd is not None:
                try:
                    await self.gw._on_message(upd)
                    ok = True
                except Exception:  # noqa: BLE001 - one bad hand-off must not stop the events loop
                    log.exception("voice %s: could not hand the transcript to the agent", hid)
            if ok:  # task 0137 (WP8): the reply to this turn may also go back as a voice note
                try:
                    mid = (card.get("msg") or {}).get("message_id")
                    voice_reply.mark_voice_turn(self.db, card.get("chat_id") or self.chat_id, mid)
                except Exception:  # noqa: BLE001 - only the voice extra is lost
                    log.exception("voice %s: could not mark the turn for a voice reply", hid)
            self.db.audit(
                f"telegram:{self.chat_id}",
                "files.voice.instruction",
                "ok" if ok else "error",
                entity=hid,
                metadata={"chars": len(card.get("transcript") or ""), "thread_id": card.get("thread_id")},
            )
            if not ok:
                async with self._lock:
                    card["dispatch"] = "lost"
                    self.store.put(hid, card)
                    await self._show(hid, card)
                    await self._save()

    # ---- events from harbor-files --------------------------------------------------------------

    async def loop(self, stop: asyncio.Event, interval: float = TICK_S) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - one bad event must not stop the loop
                log.exception("files events tick failed")
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except TimeoutError:
                pass

    async def tick(self) -> int:
        """Apply pending events to their cards. Returns how many were applied."""
        await self._loaded()
        paths = await asyncio.to_thread(pending_events, self.settings)
        applied = 0
        for path in paths:
            ev = await asyncio.to_thread(read_event, path)
            if ev is None:
                await asyncio.to_thread(finish_event, path, False, "unreadable event")
                continue
            age = await asyncio.to_thread(event_age_s, path)
            async with self._lock:
                done = await self._apply(ev, age)
                if done:
                    await self._save()
            if done:
                await asyncio.to_thread(finish_event, path, True)
                applied += 1
            if self._todo:  # W17: a fresh voice transcript goes to the agent now
                await self._run_todo()
        mf = getattr(self.gw, "matter_files", None)
        if mf is not None:  # W21: notes of files not taken, tag retries
            try:
                await mf.tick()
            except Exception:  # noqa: BLE001 - must not stop the file cards
                log.exception("matter files tick failed")
        if time.time() - self._last_prune > PRUNE_EVERY_S:
            self._last_prune = time.time()
            async with self._lock:
                if self.store.prune():
                    await self._save()
            # task 0137 (WP8): staged chat photos are kept 24 h
            await asyncio.to_thread(photo_chat.prune, self.service.cfg.home)
        return applied

    async def voice_out(self, row, claim: str) -> bool:
        """Task 0137 (WP8): the outbox hands a `voice` row here (one line in the gateway's _deliver)."""
        return await voice_reply.deliver(self.gw, row, claim)

    def _card_for_event(self, ev: dict) -> tuple[str | None, dict | None]:
        hid = ev.get("handoff")
        if isinstance(hid, str) and self.store.get(hid) is not None:
            return hid, self.store.get(hid)
        fid = int(ev.get("file_id") or 0)
        if fid and ev.get("kind") != "duplicate":
            return self.store.by_file(fid)
        return None, None

    async def _apply(self, ev: dict, age: float) -> bool:
        """True when the event is fully handled (the caller moves it to done/)."""
        kind = ev["kind"]
        fid = int(ev.get("file_id") or 0)
        plain = False
        mf = getattr(self.gw, "matter_files", None)
        if mf is not None and mf.handles(ev.get("handoff")):
            # W21: an email attachment or web download; its matter card shows it (matter_files)
            res = await mf.on_event(ev)
            if res == "wait":
                return False  # its matter may still be being opened
            if res == "done" and self.store.get(ev["handoff"]) is None:
                return True
            plain = res == "plain"  # no matter: a regular card right away, no orphan wait
        hid, card = self._card_for_event(ev)
        if card is None:
            if age < ORPHAN_AFTER_S and not plain:
                return False  # its card may not be saved yet (upload still being handled)
            if not fid:
                return True  # nothing to show it on (refused hand-off, no file)
            # no card (store lost, or another path): a fresh card in the main chat
            hid = str(ev.get("handoff") or f"f{fid}")
            card = {
                "hid": hid,
                "chat_id": self.chat_id,
                "thread_id": None,
                "name": ev.get("name") or f"file {fid}",
                "size": ev.get("size"),
                "rank": 0,
                "project": None,
                "msg_id": None,
                "outbound_id": None,
            }
            self.store.put(hid, card)
        if RANK.get(kind, 0) < int(card.get("rank") or 0):
            return True  # stale (arrived after a later stage)
        if kind == "reprocessed":  # W18: a filed card stays filed; it only gets a note
            if ev.get("title"):
                card["title"] = ev.get("title")
            card["note"] = "Read again: title, summary and tags updated."
            self.store.put(hid, card)
            return await self._show(hid, card)
        if fid:
            card["file_id"] = fid
        card["rank"] = RANK.get(kind, 0)
        card["kind"] = kind
        card.pop("note", None)
        if kind == "landed":
            card["size"] = ev.get("size", card.get("size"))
        elif kind in ("proposal", "needs_category_approval"):
            card["proposed"] = ev.get("proposed") or {}
            card.pop("pending", None)
            by = str(ev.get("by") or "")[:40]
            card["by"] = by
            if by.startswith("rule:") and by[5:].isdigit():
                count_rule_hit(self.db, int(by[5:]))  # W22: hit counts shown in /rules
        elif kind == "filed":
            card.update({k: ev.get(k) for k in ("path", "category", "subject", "title", "encrypted", "auto")})
            card.pop("pending", None)
        elif kind == "duplicate":
            card["dup"] = {k: ev.get(k) for k in ("status", "filed_at", "path", "category")}
        elif kind == "failed":
            card["error"] = ev.get("error")
        elif kind == "transcript":  # W17: a voice note's text came back
            card["voice"] = True
            card.update(
                transcript=str(ev.get("text") or ""),
                empty=bool(ev.get("empty")),
                saved=bool(ev.get("saved")),
                cut=bool(ev.get("cut")),
            )
            if card.get("dispatch") is None:  # at most once, ever
                d = voice_notes.decide_dispatch(card)
                if d == "send":
                    card["dispatch"] = "sent"
                    self._todo.append(hid)
                elif d == "stale":
                    card["dispatch"] = "stale"
                else:
                    card["dispatch"] = "lost" if card["transcript"].strip() and not card["empty"] else "none"
        self.store.put(hid, card)
        return await self._show(hid, card)

    async def _show(self, hid: str, card: dict, new: bool = False) -> bool:
        """Put the card's current state on Telegram: edit its message, or (no message yet, or it
        cannot be edited) a new one through the outbox. False = try again later."""
        text, markup = render(card)
        msg_id = card.get("msg_id")
        if msg_id is None and card.get("outbound_id") and not new:
            o = self.db.one("SELECT * FROM outbound_message WHERE id=?", (card["outbound_id"],))
            if o is not None and o["status"] == "sent" and o["telegram_message_id"]:
                msg_id = card["msg_id"] = int(o["telegram_message_id"])
                if o["message_thread_id"] is not None:
                    card["thread_id"] = o["message_thread_id"]  # the topic may have been recreated
            elif o is not None and o["status"] != "failed":
                return False  # the receipt is not out yet; the edit follows once it is
        if msg_id is not None and not new:
            try:
                await self.gw.edit_formatted(card["chat_id"], msg_id, text, reply_markup=_markup(markup))
                return True
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    return True
                log.info("file card %s: edit refused (%s); sending a new card", hid, e)
            except TelegramError as e:
                log.info("file card %s: edit failed (%s); retrying later", hid, type(e).__name__)
                return False
        card["msg_id"] = None
        card["outbound_id"] = self.db.enqueue_outbound(
            card["chat_id"], card.get("thread_id"), text, None, None, "coordinator", reply_markup=markup
        )
        self.store.put(hid, card)
        return True

    # ---- buttons -------------------------------------------------------------------------------

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return bool(data) and data.startswith(CB_PREFIX)

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        # the gateway admitted only the authorized user in his private chat; checked again because
        # these buttons file, move and send files (same Telegram ID lock, defense in depth)
        if (
            uid != self.gw.authorized_user_id
            or msg is None
            or msg.chat.type != "private"
            or msg.chat.id != uid
        ):
            self.db.audit(f"telegram:{uid}", "files.callback", "refused", metadata={"data": str(q.data)[:40]})
            await self.gw.bot.answer_callback_query(q.id, text="Not allowed.")
            return
        parts = (q.data or "").split(":")
        if len(parts) < 3 or parts[1] not in OPS or not (parts[2].isascii() and parts[2].isdigit()):
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        op, fid, arg = parts[1], int(parts[2]), (parts[3] if len(parts) > 3 else None)
        await self._loaded()
        async with self._lock:
            note = await self._button(op, fid, arg, msg)
            await self._save()
        if self._todo:  # W17: [Send it] on a late voice transcript
            await self._run_todo()
        try:
            await self.gw.bot.answer_callback_query(q.id, text=(note or "")[:190] or None)
        except TelegramError as e:
            log.info("answerCallbackQuery failed: %s", type(e).__name__)
        await self.gw.flush_outbox()

    def _card_from_message(self, fid: int, msg) -> tuple[str, dict]:
        hid, card = self.store.by_file(fid)
        if card is None:
            hid = f"f{fid}"
            card = {
                "hid": hid,
                "file_id": fid,
                "chat_id": msg.chat.id,
                "thread_id": msg.message_thread_id,
                "name": f"file {fid}",
                "rank": 0,
                "kind": "landed",
                "project": None,
                "outbound_id": None,
            }
        card["msg_id"] = msg.message_id
        card["chat_id"] = msg.chat.id
        return hid, card

    async def _button(self, op: str, fid: int, arg: str | None, msg) -> str:
        """One button. Returns the short toast text. Holds self._lock."""
        if op in ("x", "d", "i"):  # list buttons (/find, /inbox, duplicate [Open]): no card edit
            return await self._list_button(op, fid, msg)
        hid, card = self._card_from_message(fid, msg)
        try:
            if op in ("c", "ua", "o"):
                card.pop("pending", None)
                await self._picker(hid, card, full=(op == "o"))
                return ""
            if op == "k":
                if not arg or not _CATEGORY.match(arg):
                    return "Unknown category."
                card["pending"] = {"category": arg, "at": time.time()}
                self.store.put(hid, card)
                await self._show(hid, card)
                return f"{arg}: reply with a subfolder, or tap No subfolder."
            if op == "b":
                card.pop("pending", None)
                self.store.put(hid, card)
                await self._show(hid, card)
                return ""
            if op == "s":
                pend = card.get("pending")
                if not pend:
                    return "Pick a category first."
                return await self._change(hid, card, pend["category"], None)
            if op == "p":
                if not card.get("project"):
                    return "This file was not sent in a project topic."
                return await self._change(hid, card, PROJECT_CATEGORY, card["project"])
            if op == "y":
                res = await self.client.decide(fid, "accept")
                card["kind"] = "filed" if res.get("status") == "filed" else "filing"
                if card["kind"] == "filed":
                    await self._refresh_filed(card, fid)
                self.store.put(hid, card)
                await self._show(hid, card)
                return "Filed." if card["kind"] == "filed" else "Filing..."
            if op == "n":
                await self.client.decide(fid, "later")
                card["kind"] = "later"
                self.store.put(hid, card)
                await self._show(hid, card)
                return "Left in your inbox."
            if op == "ap":
                cat = (card.get("proposed") or {}).get("category")
                if not cat or not _CATEGORY.match(cat):
                    return "Nothing to approve; use Change."
                await self.client.approve_category(cat)
                self.db.audit(f"telegram:{self.chat_id}", "files.category.approve", "ok", entity=cat)
                return await self._change(
                    hid, card, cat, (card.get("proposed") or {}).get("subject"), ask=False
                )
            if op == "a":
                rq = card.get("rule_q")
                if not rq or card.get("rule") is not None:
                    return "Nothing to save."
                try:
                    req_id = await asyncio.to_thread(
                        self.rules.record,
                        "files",
                        rq["condition"],
                        rq["action"],
                        {"file_id": fid, "caller": self.settings.caller, "handoff": hid},
                        f"telegram:{self.chat_id}",
                        rq["plain"],
                    )
                except ValueError as e:  # W22: a rule the table refuses (shape, too many rules)
                    card["note"] = f"Could not save the rule: {str(e)[:150]}."
                    self.store.put(hid, card)
                    await self._show(hid, card)
                    return "Not saved."
                row = self.db.one("SELECT rule_id FROM rule WHERE request_id=?", (req_id,))
                card["rule_id"] = int(row["rule_id"]) if row is not None else None
                card["rule"] = "saved"
                self.store.put(hid, card)
                await self._show(hid, card)
                return "Saved."
            if op in ("t", "m"):  # W17: answer to "song or speech?"
                res = await self.client.audio_choice(fid, "transcribe" if op == "t" else "catalog")
                card["kind"] = "landed"
                card["note"] = (
                    "Transcribing; a proposal follows."
                    if res.get("status") == "transcribing"
                    else "Cataloged only (not transcribed); a proposal follows."
                )
                self.store.put(hid, card)
                await self._show(hid, card)
                return "Transcribing." if op == "t" else "Catalog only."
            if op in ("v", "g"):  # W17: a late voice transcript: send it or not
                if card.get("dispatch") != "stale":
                    return "Already handled."
                card["dispatch"] = "sent" if op == "v" else "ignored"
                if op == "v":
                    self._todo.append(hid)
                self.store.put(hid, card)
                await self._show(hid, card)
                return "Sent to the agent." if op == "v" else "Ignored."
            if op == "j":
                card["rule"] = "declined"
                self.store.put(hid, card)
                await self._show(hid, card)
                return "Only this one."
        except FilesUnavailable as e:
            log.info("files button %s on %s: %s", op, fid, e)
            card["note"] = "The file service is not responding; try again in a minute."
            self.store.put(hid, card)
            await self._show(hid, card)
            return "File service not responding."
        except FilesRefused as e:
            return await self._refused(hid, card, fid, e)
        return ""

    async def _refused(self, hid: str, card: dict, fid: int, e: FilesRefused) -> str:
        if e.status == 404:
            card["kind"], card["error"] = "failed", "not found in the catalog"
        elif e.status == 409:
            # already decided elsewhere (another card, /inbox, a retry): show what it is now
            try:
                f = await self.client.get(fid)
                if f.get("status") == "filed":
                    card["kind"] = "filed"
                    card.update(
                        {"path": f.get("final_path"), "title": f.get("title"), "category": f.get("category")}
                    )
            except (FilesUnavailable, FilesRefused):
                pass
            card["note"] = f"Not done: {e.detail}."
        else:
            card["note"] = f"Not done: {e.detail}."
        self.store.put(hid, card)
        await self._show(hid, card)
        return f"Not done: {e.detail}"[:190]

    async def _refresh_filed(self, card: dict, fid: int) -> None:
        try:
            f = await self.client.get(fid)
        except (FilesUnavailable, FilesRefused):
            return
        card.update(
            {"path": f.get("final_path"), "title": f.get("title"), "category": f.get("category"), "rank": 3}
        )

    async def _change(
        self, hid: str, card: dict, category: str, subject: str | None, ask: bool = True
    ) -> str:
        """[Change] finished: file with the chosen category (+ subfolder), then ask [Always]."""
        res = await self.client.decide(card["file_id"], "change", category=category, subject=subject or "")
        card.pop("pending", None)
        card["kind"] = "filed" if res.get("status") == "filed" else "filing"
        f = None
        try:
            f = await self.client.get(card["file_id"])
        except (FilesUnavailable, FilesRefused):
            pass
        if f and f.get("status") == "filed":
            card.update(
                {
                    "path": f.get("final_path"),
                    "title": f.get("title"),
                    "category": f.get("category"),
                    "rank": 3,
                }
            )
        if ask:
            card["rule_q"] = rule_question(card, f, category, subject, self.settings.caller)
            card["rule"] = None
        self.store.put(hid, card)
        await self._show(hid, card)
        return "Filed." if card["kind"] == "filed" else "Filing..."

    async def _picker(self, hid: str, card: dict, full: bool) -> None:
        """[Change]: three likely categories + [Other...]; [Other...]: every category."""
        cats = [c["path"] for c in await self.client.categories() if c.get("level") == 1]
        fid = card["file_id"]
        proposed = (card.get("proposed") or {}).get("category")
        if full:
            choice = cats
        else:
            alts = [a for a in ((card.get("proposed") or {}).get("alternatives") or []) if a in cats]
            order = alts + [c for c in FALLBACK_ORDER if c in cats] + cats
            choice = []
            for c in order:
                if c != proposed and c not in choice:
                    choice.append(c)
            choice = choice[:TOP_ALTERNATIVES]
        btns = [_btn(c, f"fp:k:{fid}:{c}") for c in choice]
        rows = [btns[i : i + 3] for i in range(0, len(btns), 3)]
        tail = [_btn("Back", f"fp:b:{fid}")]
        if not full:
            tail.insert(0, _btn("Other...", f"fp:o:{fid}"))
        rows.append(tail)
        if card.get("project"):
            rows.insert(0, [_btn(f"{PROJECT_CATEGORY}/{card['project']}", f"fp:p:{fid}")])
        text = pilot_says(f"{display_name(card.get('name') or 'file')}: which category?")
        try:
            await self.gw.edit_formatted(
                card["chat_id"], card["msg_id"], text, reply_markup=_markup(_kb(rows))
            )
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
        self.store.put(hid, card)

    # ---- the subfolder as a text reply ---------------------------------------------------------

    async def on_message(self, update) -> bool:
        """True if the message was the subfolder for a card waiting for one: a real reply to the
        card, or a single word in the same topic when exactly one card there waits (10 min)."""
        m = update.message
        if m is None or not m.text:
            return False
        await self._loaded()
        chat_id, thread_id, text = m.chat.id, m.message_thread_id, m.text.strip()
        r = m.reply_to_message
        reply_to = r.message_id if r is not None and r.message_id != thread_id else None
        hid, card = None, None
        if reply_to is not None:
            hid, card = self.store.by_message(chat_id, reply_to)
            if card is not None and not card.get("pending"):
                return False
        if card is None:
            if len(text.split()) != 1 or text.startswith("/"):
                return False
            now = time.time()
            waiting = [
                (h, c)
                for h, c in self.store.cards.items()
                if c.get("pending")
                and c.get("chat_id") == chat_id
                and c.get("thread_id") == thread_id
                and now - float(c["pending"].get("at") or 0) < SUBFOLDER_WAIT_S
            ]
            if len(waiting) != 1:
                return False
            hid, card = waiting[0]
        topic = self.service.topic_for(chat_id, thread_id)
        cid = int(
            self.db.conversation_for(chat_id, thread_id, topic.key, topic.name, topic.target)[
                "conversation_id"
            ]
        )
        if self.db.inbound_message_exists(cid, m.message_id):
            return True
        self.db.add_message(cid, "in", "user", text[:500], telegram_message_id=m.message_id)
        subject = slug(text, 60)
        if not subject or not _SUBJECT.match(subject):
            self.service.reply(
                chat_id,
                thread_id,
                pilot_says("A subfolder is lowercase words joined by hyphens, like chase-bank."),
                cid,
            )
            return True
        async with self._lock:
            try:
                await self._change(hid, card, card["pending"]["category"], subject)
            except FilesUnavailable:
                self.service.reply(
                    chat_id,
                    thread_id,
                    pilot_says("The file service is not responding; try again in a minute."),
                    cid,
                )
            except FilesRefused as e:
                await self._refused(hid, card, int(card["file_id"]), e)
            await self._save()
        return True

    # ---- commands and list buttons -------------------------------------------------------------

    async def on_command(self, cmd: str, arg: str, update) -> None:
        m = update.message
        chat_id, thread_id = m.chat.id, m.message_thread_id
        cid, done = self.gw._record_command(chat_id, thread_id, m.message_id, f"/{cmd} {arg}".strip())
        if done:
            return
        try:
            if cmd == "find":
                text, markup = await self._find(arg)
            elif cmd == "files":
                text, markup = await self._files()
            elif cmd == "reprocess":
                text, markup = await self._reprocess(arg)
            else:
                text, markup = await self._inbox()
        except FilesUnavailable as e:
            text, markup = f"Files: {e}. Try again later.", None
        except FilesRefused as e:
            text, markup = f"Files: {e.detail}.", None
        self.db.enqueue_outbound(
            chat_id, thread_id, pilot_says(text), cid, None, "coordinator", reply_markup=markup
        )
        await self.gw.flush_outbox()

    async def _find(self, arg: str) -> tuple[str, dict | None]:
        q, filters = parse_find(arg)
        if not q and not filters:
            return "Usage: /find <words> [in:<category>] [type:pdf] [2025]", None
        rows = await self.client.find(q, limit=FIND_LIMIT, **filters)
        if not rows:
            return "Nothing found.", None
        lines, kb = [f"Found {len(rows)}:"], []
        for n, r in enumerate(rows, 1):
            lines.append(f"{n}. {_line(r)}")
            kb.append(
                [_btn(f"Send {n}", f"fp:x:{r['file_id']}"), _btn(f"Details {n}", f"fp:d:{r['file_id']}")]
            )
        return "\n".join(lines), _kb(kb)

    async def _reprocess(self, arg: str) -> tuple[str, dict | None]:
        """W18 /reprocess <file id>: harbor-files queues it; the card or a note shows the result."""
        a = arg.strip().lstrip("#")
        if not a.isdigit():
            return "Usage: /reprocess <file id> (the number in /find, /files or Details).", None
        res = await self.client.reprocess(int(a))
        if res.get("mode") == "refresh":
            return f"File {int(a)} will be read again; title, summary and tags are updated in place.", None
        return f"File {int(a)} goes through reading and classifying again; a new proposal follows.", None

    async def _files(self) -> tuple[str, dict | None]:
        res = await self.client.recent("filed", 10)
        rows = res.get("results") or []
        lines = ["Last filed:" if rows else "Nothing filed yet."]
        lines += [f"- {_line(r)}" for r in rows]
        lines.append(f"Waiting for you: {int(res.get('pending') or 0)} (/inbox).")
        return "\n".join(lines), None

    async def _inbox(self) -> tuple[str, dict | None]:
        res = await self.client.recent("pending", 10)
        rows = res.get("results") or []
        if not rows:
            return "Nothing waiting for you.", None
        total = int(res.get("pending") or len(rows))
        lines = [f"Waiting for you ({total}):"]
        kb = []
        for n, r in enumerate(rows, 1):
            name = display_name(r.get("original_name") or f"file {r['file_id']}")
            lines.append(f"{n}. {name} ({r.get('status')}, received {(r.get('received_at') or '')[:10]})")
            kb.append([_btn(f"Open {n}", f"fp:i:{r['file_id']}")])
        return "\n".join(lines), _kb(kb)

    async def _list_button(self, op: str, fid: int, msg) -> str:
        chat_id, thread_id = msg.chat.id, msg.message_thread_id
        try:
            if op == "d":
                f = await self.client.get(fid)
                self.service.reply(chat_id, thread_id, pilot_says(_details(f)))
                return ""
            if op == "i":
                f = await self.client.get(fid)
                hid, card = self.store.by_file(fid)
                if card is None:
                    hid = f"f{fid}"
                    card = {"hid": hid, "file_id": fid, "rank": 0, "project": None}
                card.update({"chat_id": chat_id, "thread_id": thread_id, "msg_id": None, "outbound_id": None})
                card["name"] = f.get("original_name") or card.get("name")
                card["size"] = f.get("size")
                st = f.get("status")
                if st in ("proposed", "awaiting_confirm") and f.get("category"):
                    card["kind"] = "proposal"
                    card["proposed"] = card.get("proposed") or {
                        "category": f.get("category"),
                        "subject": f.get("subfolder"),
                        "title": f.get("title"),
                        "doc_date": f.get("doc_date"),
                        "confidence": f.get("confidence"),
                    }
                else:
                    card["kind"] = (
                        "later"
                        if st in ("landed", "processing", "awaiting_confirm", "proposed")
                        else (st or "landed")
                    )
                card.pop("pending", None)
                self.store.put(hid, card)
                await self._show(hid, card, new=True)
                return ""
            # x: [Send] / [Open]: harbor-files copies the filed file to our spool; we send and delete
            res = await self.client.export(fid)
            path = Path(str(res.get("path") or ""))
            # only a file inside our own export spool is ever sent (never a path taken as-is)
            if not path.is_relative_to(self.settings.export_dir) or ".." in path.parts:
                log.warning("files export for %s returned a path outside the export spool", fid)
                return "Refused: unexpected path."
            data = await asyncio.to_thread(path.read_bytes)
            try:
                await self.gw.bot.send_document(
                    chat_id=chat_id,
                    document=InputFile(data, filename=str(res.get("name") or path.name)[:200]),
                    message_thread_id=thread_id,
                )
            finally:
                await asyncio.to_thread(remove_quietly, path)
            self.db.audit(f"telegram:{self.chat_id}", "files.send", "ok", entity=f"file:{fid}")
            return "Sent."
        except FilesUnavailable:
            return "The file service is not responding; try again later."
        except FilesRefused as e:
            return f"Not done: {e.detail}"[:190]
        except TelegramError as e:
            log.info("files send %s failed: %s", fid, e)
            return "Telegram refused the file."


def _markup(d: dict | None) -> InlineKeyboardMarkup | None:
    if not d:
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(b["text"], callback_data=b["callback_data"]) for b in row]
            for row in d["inline_keyboard"]
        ]
    )


def _line(r: dict) -> str:
    title = display_name(r.get("title") or r.get("original_name") or f"file {r.get('file_id')}")
    day = r.get("doc_date") or (r.get("filed_at") or r.get("received_at") or "")[:10]
    where = library_dir(r.get("final_path")) or r.get("category") or ""
    return " · ".join(x for x in (title, day, where) if x)


def _details(f: dict) -> str:
    lines = [display_name(f.get("title") or f.get("original_name") or "file")]
    for label, key in (
        ("Original name", "original_name"),
        ("Status", "status"),
        ("Category", "category"),
        ("Subfolder", "subfolder"),
        ("Date", "doc_date"),
        ("Filed", "filed_at"),
        ("Type", "mime"),
        ("Sensitivity", "sensitivity"),
    ):
        v = f.get(key)
        if v:
            lines.append(f"{label}: {display_name(str(v)) if key == 'original_name' else v}")
    if f.get("size") is not None:
        lines.append(f"Size: {human_size(f.get('size'))}")
    if f.get("tags"):
        lines.append("Tags: " + ", ".join(f["tags"]))
    if f.get("summary"):
        lines.append(f"Summary: {str(f['summary'])[:600]}")
    if f.get("final_path"):
        lines.append(f"Where: {library_dir(f['final_path'])}")
    if f.get("encrypted"):
        lines.append("Encrypted: yes (age)")
    if f.get("hold_reason"):
        lines.append("Held in the inbox: waiting for the encryption key")
    lines.append(f"File id: {f.get('file_id')} (/reprocess {f.get('file_id')} reads it again)")
    return "\n".join(lines)
