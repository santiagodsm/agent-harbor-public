"""A photo the owner sends becomes a chat turn (task 0137, WP8; CHAT_EXPERIENCE_DESIGN 6.1).

In any topic except the file-only ones, a photo (with or without a caption) is:
1. filed as before (FilesDesk.on_upload: the unchanged background hand-off to harbor-files), and
2. a chat turn: the caption is the message (no caption: "(photo)"), with the photo attached.

The attachment: the largest Telegram size (a JPEG of at most 2,560 px), copied as is into the
internal-disk staging dir `<home>/staging/chat/u<update_id>/photo.jpg`, kept 24 h (`prune`, called
hourly from the files desk loop). The downscale to at most 1,568 px happens on the worker
(worker/attachments.py, `/usr/bin/sips`): CLAUDE.md Rule 1, the coordinator process never starts a
process (tests/test_phase1_rule1.py). Width and height are Telegram's. The inbound message row gets
`attachment_json` (migration 0052): {"kind": "photo", "path", "mime", "width", "height", "name"}.
The task prompt carries one marker line in front of the caption (`submit_chat`'s preamble, so the
stored message stays what he wrote):

    [[harbor-attachment:photo:<absolute staged path>]]

The worker turns the marker into "Read ./attachments/<name>" after copying the file into the
conversation folder (worker/attachments.py); the API fast path builds an image block from it.

File-only topics (no chat turn): a topic named/keyed Files or Inbox (none exists today; kept for
the design rule), Alerts & Approvals (chat is refused there), and registered project topics
(`project:<name>`: plain text there starts a /dev task, a photo must not).

Fail safe: a staging failure, the switch `photo_chat` off, or any error here leaves the upload to
the file pipeline exactly as before. Replays (recovery after a crash) never create a second turn:
the task is found by the update id (submit_chat idempotency) before anything is staged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from pathlib import Path

log = logging.getLogger("agent_harbor.gateway.photo_chat")

SWITCH = "photo_chat"
KEEP_S = 24 * 3600
MAX_STAGE_BYTES = 20 * 1024 * 1024  # a bot downloads at most 20 MB; Telegram photos are far smaller
NO_CAPTION = "(photo)"
MARKER_PREFIX = "[[harbor-attachment:photo:"
FILE_ONLY_KEYS = frozenset({"files", "inbox", "alerts"})
FILE_ONLY_NAMES = frozenset({"files", "inbox", "files inbox"})
PROJECT_PREFIX = "project:"


def staging_root(home: Path) -> Path:
    return Path(home) / "staging" / "chat"


def wants_chat(topic, m) -> bool:
    """True when this message is a photo that should also become a chat turn here."""
    if m is None or not getattr(m, "photo", None):
        return False
    key = (getattr(topic, "key", "") or "").lower()
    name = (getattr(topic, "name", "") or "").strip().lower()
    if key in FILE_ONLY_KEYS or name in FILE_ONLY_NAMES or key.startswith(PROJECT_PREFIX):
        return False
    return True


def marker(path: Path) -> str:
    return f"{MARKER_PREFIX}{path}]]"


def _switch_on() -> bool:
    try:
        from agent_harbor.awareness import switches

        return switches.enabled(SWITCH)
    except Exception:  # noqa: BLE001
        return True


def stage(src: Path, dest_dir: Path, size=None, name: str = "photo.jpg") -> dict | None:
    """Copy the downloaded photo into `dest_dir`; the attachment dict, or None when it could not be
    staged (then the turn goes without the photo; filing is unaffected). Blocking: run it in a
    thread. `size` is Telegram's PhotoSize (width/height), when known."""
    try:
        if src.stat().st_size > MAX_STAGE_BYTES:
            return None
        dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        out = dest_dir / name
        shutil.copyfile(src, out)
        out.chmod(0o600)
    except OSError as e:
        log.warning("photo staging failed: %s", type(e).__name__)
        return None
    return {
        "kind": "photo",
        "path": str(out),
        "mime": "image/jpeg",
        "width": getattr(size, "width", None),
        "height": getattr(size, "height", None),
        "name": name,
    }


def prune(home: Path, keep_s: float = KEEP_S, now: float | None = None) -> int:
    """Remove staged turn folders older than keep_s. Blocking: run it in a thread. Returns count."""
    root = staging_root(home)
    now = time.time() if now is None else now
    n = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for d in entries:
        try:
            if d.is_dir() and not d.is_symlink() and now - d.stat().st_mtime > keep_s:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        except OSError:
            continue
    return n


async def submit(desk, update, topic, downloaded: Path) -> int | None:
    """After the photo is downloaded (and before it is handed to harbor-files): submit the chat turn.
    Returns the task id or None. Never raises."""
    m = update.message
    try:
        if not wants_chat(topic, m) or not _switch_on():
            return None
        db, service = desk.db, desk.service
        if db.task_for_update(update.update_id) is not None:
            return None  # replay: the turn exists
        d = staging_root(service.cfg.home) / f"u{int(update.update_id)}"
        att = await asyncio.to_thread(stage, downloaded, d, m.photo[-1])
        caption = (m.caption or "").strip() or NO_CAPTION
        chat_id, thread_id = m.chat.id, m.message_thread_id
        pre = marker(Path(att["path"])) if att else "(He sent a photo, but it could not be prepared.)"
        with db.tx() as c:  # task + attachment visible to the worker together (a lease waits for COMMIT)
            tid = service.submit_chat(chat_id, thread_id, caption, update.update_id, None, preamble=pre)
            if tid is not None and att:
                c.execute(
                    "UPDATE message SET attachment_json=? WHERE task_id=? AND direction='in'",
                    (json.dumps(att, sort_keys=True), int(tid)),
                )
        if tid is not None:
            db.audit(
                f"telegram:{int(m.from_user.id)}" if m.from_user else "telegram",
                "photo_chat.submit",
                "ok" if att else "no_attachment",
                entity=f"task:{tid}",
                metadata={"width": (att or {}).get("width"), "height": (att or {}).get("height")},
            )
            await desk.gw._typing(chat_id, thread_id, tid)
            # task 0138: WP5's 👀 + draft tracking for photo turns too (typed turns get it in the
            # gateway's _on_message wrapper; photos come through the files desk instead)
            drafts = getattr(desk.gw, "drafts", None)
            if drafts is not None and drafts.enabled():
                await drafts.seen(chat_id, m.message_id)
                drafts.track(int(tid), chat_id, thread_id, m.message_id)
        return tid
    except Exception:  # noqa: BLE001 - filing goes on regardless
        log.exception("photo chat turn for update %s failed", getattr(update, "update_id", "?"))
        return None
