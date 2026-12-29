"""Files that came with a matter: the filing row inside the matter card (W21, task 0055;
the design notes steps 3-7 and 8.2; the design notes).

Email attachments and web downloads reach harbor-files through engine/file_intake.py, which leaves
a link sidecar per hand-off (`<home>/spool/files-links/<caller>/<handoff>.json`). This desk:

- takes harbor-files' events for those hand-offs (ids `mail-*`, `web-*`, `drive-*`) from the files
  desk (gateway/files_topic.py hands them over first), finds the matter (the sidecar's matter id,
  or the matter linked to the sidecar's item, e.g. the email; while the email path has not recorded
  the run yet it waits, up to the sidecar's `wait_until`), then:
    * links the catalog file to the matter (`matter_link kind=file, ref=<file id>`, W13 store),
    * tags the catalog row `matter:<id>` (harbor-files POST /v1/files/<id>/link; retried while the
      service does not answer),
    * keeps the file's filing state (reading / proposal / filed / failed) and flags the matter card
      for an in-place edit; the card shows one row per file:
      "EOB-4471.pdf → health/acme-insurance/2026" with [OK] [Change] while a proposal waits.
  No matter (none was opened for that email, or the wait ran out): the files desk shows its usual
  file card instead.
- notes files that were NOT taken (too large, a program, wrong type...) on the matter, so a missing
  attachment is never silent (sidecars `refused-*.json`).
- handles the row's buttons `mf:y:<file id>` ([OK]: accept the proposal) and `mf:c:<file id>`
  ([Change]: posts the regular file card under the matter card, where the category picker,
  subfolder reply and [Always] work as for any upload).

Rules kept: buttons only for the authorized user in his private chat (checked again here); nothing
blocks the event loop (sidecar reads and the state file go through threads; the matter card reads
only this desk's in-memory state); harbor-files calls have the files client's short timeouts.
File names, subjects and URLs are untrusted text: shown as data (display_name strips markdown).

State: `<home>/data/matter-files.json` (one writer, this process), like files-cards.json. Losing it
loses only the filing rows of old matters; the links in agent.sqlite and the tags stay.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from agent_harbor.coordinator.files_client import FilesRefused, FilesUnavailable
from agent_harbor.coordinator.files_handoff import display_name, human_size
from agent_harbor.engine import file_intake as FI
from agent_harbor.engine import matters as M

log = logging.getLogger("agent_harbor.gateway.matter_files")

CB_PREFIX = "mf:"
OPS = ("y", "c")
STATE_FILE = "matter-files.json"
KEEP_DAYS = 60
MAX_ROWS = 5  # filing rows shown in one card (the rest: /matter <n>)
RANK = {
    "landed": 1,
    "drive_not_responding": 1,
    "proposal": 2,
    "needs_category_approval": 2,
    "later": 2,
    "filing": 3,
    "filed": 4,
    "duplicate": 4,
    "rejected": 4,
    "failed": 4,
    "refused": 4,
}
ACTOR = "engine"


def library_dir(path: str | None) -> str:
    """`agent-harbor/personal/library/health/acme/2026/x.pdf` -> `health/acme/2026`."""
    parts = (path or "").split("/")
    if "library" in parts:
        parts = parts[parts.index("library") + 1 : -1]
        return "/".join(parts)
    return ""


def proposed_dir(prop: dict) -> str:
    cat = prop.get("category") or "?"
    sub = prop.get("subject")
    year = (prop.get("doc_date") or "")[:4] or time.strftime("%Y")
    return "/".join(x for x in (cat, sub, year) if x)


def row_line(r: dict, n: int | None) -> str:
    """One filing row of the matter card. Pure (tests call it)."""
    name = display_name(r.get("name") or "file")
    lead = f"📎 {n}. " if n is not None else "📎 "
    k = r.get("kind")
    if k == "proposal":
        return f"{lead}{name} → {proposed_dir(r.get('proposed') or {})}"
    if k == "needs_category_approval":
        return f"{lead}{name}: nothing fits; choose a folder"
    if k == "later":
        return f"{lead}{name}: left in your inbox"
    if k == "filing":
        return f"{lead}{name}: filing..."
    if k == "filed":
        where = library_dir(r.get("path")) or r.get("category") or "the library"
        return f"{lead}{name} filed in {where}"
    if k == "duplicate":
        dup = r.get("dup") or {}
        if dup.get("status") == "filed":
            return (
                f"{lead}{name}: already filed in {library_dir(dup.get('path')) or dup.get('category') or '?'}"
            )
        return f"{lead}{name}: already received earlier"
    if k == "rejected":
        return f"{lead}{name}: not filed (in the trash for 30 days)"
    if k == "failed":
        return f"{lead}{name}: could not be processed ({str(r.get('error') or 'error')[:80]})"
    if k == "refused":
        return f"{lead}{name}: not saved ({str(r.get('reason') or 'refused')[:100]})"
    if k == "drive_not_responding":
        return f"{lead}{name}: saved; the storage drive is not responding"
    return f"{lead}{name} ({human_size(r.get('size'))}): reading it..."


def row_buttons(r: dict, n: int | None) -> list[dict]:
    fid = r.get("file_id")
    if not fid or r.get("kind") not in ("proposal", "needs_category_approval", "later"):
        return []
    tag = f" {n}" if n is not None else ""
    out = []
    if r.get("kind") == "proposal":
        out.append({"text": f"OK{tag}", "callback_data": f"{CB_PREFIX}y:{int(fid)}"})
    out.append({"text": f"Change{tag}", "callback_data": f"{CB_PREFIX}c:{int(fid)}"})
    return out


class MatterFiles:
    def __init__(self, gateway):
        self.gw = gateway
        self.rows: dict[str, dict] = {}  # hand-off id (or refused-<key>) -> row
        self.loaded = False
        self._last_prune = 0.0

    # ---- plumbing --------------------------------------------------------------------------------

    @property
    def db(self):
        return self.gw.service.db

    @property
    def files(self):
        return self.gw.files

    @property
    def home(self) -> Path:
        return self.files.settings.home

    @property
    def caller(self) -> str:
        return self.files.settings.caller

    @property
    def state_path(self) -> Path:
        return self.home / "data" / STATE_FILE

    @staticmethod
    def handles(hid) -> bool:
        return isinstance(hid, str) and hid.startswith(FI.INTAKE_PREFIXES)

    @staticmethod
    def is_callback(data: str | None) -> bool:
        return bool(data) and data.startswith(CB_PREFIX)

    def _load_sync(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            rows = data.get("rows") if isinstance(data, dict) else None
            self.rows = {str(k): v for k, v in (rows or {}).items() if isinstance(v, dict)}
        except FileNotFoundError:
            self.rows = {}
        except (OSError, ValueError):
            try:  # a damaged state file is set aside, never silently overwritten
                os.replace(self.state_path, self.state_path.with_name(f"{STATE_FILE}.bad-{int(time.time())}"))
            except OSError:
                pass
            self.rows = {}
        self.loaded = True

    def _save_sync(self) -> None:
        p = self.state_path
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
        body = json.dumps({"v": 1, "rows": self.rows}, ensure_ascii=False, sort_keys=True).encode()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, p)

    async def _loaded(self) -> None:
        if not self.loaded:
            await asyncio.to_thread(self._load_sync)

    async def _save(self) -> None:
        await asyncio.to_thread(self._save_sync)

    def by_file(self, file_id: int) -> tuple[str | None, dict | None]:
        for k, r in self.rows.items():
            if r.get("file_id") == int(file_id) and r.get("matter"):
                return k, r
        return None, None

    # ---- the matter card -------------------------------------------------------------------------

    def card_extra(self, matter_id: int) -> tuple[list[str], list[list[dict]]]:
        """Lines and button rows for one matter card. In memory only (called inside the matters
        desk's DB transactions): nothing is read from disk here."""
        rows = sorted(
            (r for r in self.rows.values() if r.get("matter") == int(matter_id)),
            key=lambda r: (float(r.get("created") or 0), str(r.get("name"))),
        )
        if not rows:
            return [], []
        shown = rows[:MAX_ROWS]
        numbered = len(shown) > 1
        lines, buttons = [], []
        for i, r in enumerate(shown, 1):
            n = i if numbered else None
            lines.append(row_line(r, n))
            b = row_buttons(r, n)
            if b:
                buttons.append(b)
        if len(rows) > MAX_ROWS:
            lines.append(f"+{len(rows) - MAX_ROWS} more files: /matter {int(matter_id)}")
        return lines, buttons

    def _touch(self, matter_id: int) -> None:
        """Flag the matter card for an in-place edit (silent): the same rule as W13's own
        `_touch_card` (post if it was never sent, else edit)."""
        with self.db.tx() as c:
            c.execute(
                "UPDATE matter SET card_state=CASE WHEN card_outbound_id IS NULL THEN 'post' ELSE 'edit' END"
                " WHERE matter_id=?",
                (int(matter_id),),
            )

    # ---- resolving the matter --------------------------------------------------------------------

    def _resolve(self, link: dict, now: float) -> tuple[int | None, bool]:
        """(matter id or None, final). Not final = wait and ask again on the next event tick."""
        store = M.Matters(self.db)
        # matters live in the personal bot's matter scope (`personal:owner`); the sidecar's
        # `scope` is the files scope (`personal`). This desk serves the personal bot only.
        if (link.get("scope") or FI.SCOPE) != FI.SCOPE:
            return None, True
        scope = M.PERSONAL.scope
        mid = link.get("matter")
        if isinstance(mid, int) and not isinstance(mid, bool):
            m = store.get(mid)
            # the sidecar is written by our own code; the scope check is defense in depth
            return (mid if m is not None and m["scope"] == scope else None), True
        item = link.get("item")
        if isinstance(item, str) and ":" in item:
            kind, ref = item.split(":", 1)
            if kind in M.LINK_KINDS and ref:
                rows = store.find_by_link(scope, kind, ref)
                if rows:
                    return int(rows[-1]["matter_id"]), True
                if kind == "email" and self.db.one(
                    "SELECT 1 FROM mail_item WHERE message_id=? AND scope=?", (ref, scope)
                ):
                    return None, True  # the email path recorded the run and opened no matter
        return None, now >= float(link.get("wait_until") or 0)

    def _link_file(self, r: dict) -> None:
        """matter_link kind=file once per (matter, file); W13 records it in the matter's history."""
        if r.get("linked") or not r.get("file_id") or not r.get("matter"):
            return
        origin = f"{r.get('channel') or 'file'}:{(r.get('item') or r.get('hid') or '')}"[:120]
        try:
            M.Matters(self.db).link(
                int(r["matter"]),
                "file",
                str(int(r["file_id"])),
                actor=ACTOR,
                origin=origin,
                label=str(r.get("name") or "")[:200],
            )
        except M.NotFound:
            r["matter"] = None  # deleted meanwhile
            return
        r["linked"] = True

    async def _tag(self, r: dict) -> None:
        if r.get("tagged") or not r.get("file_id") or not r.get("matter"):
            return
        try:
            await self.files.client.link_matter(int(r["file_id"]), int(r["matter"]))
            r["tagged"] = True
        except FilesUnavailable as e:
            log.info("matter tag for file %s postponed: %s", r.get("file_id"), e)
        except FilesRefused as e:
            log.warning("matter tag for file %s refused: %s", r.get("file_id"), e.detail)
            r["tagged"] = True  # 404/422 will not change by retrying

    # ---- events (called by the files desk, under its lock) ---------------------------------------

    async def on_event(self, ev: dict) -> str:
        """`done` (shown on the matter card), `plain` (no matter: the files desk shows its own card)
        or `wait` (the matter may still be opened: keep the event and try again)."""
        await self._loaded()
        hid = ev.get("handoff")
        now = time.time()
        r = self.rows.get(hid)
        if r is None:
            link = await asyncio.to_thread(FI.read_link, self.home, hid, self.caller)
            if link is None:
                return "plain"  # not one of ours (no sidecar): treated like any upload
            r = {
                "hid": hid,
                "channel": link.get("channel"),
                "scope": link.get("scope"),
                "item": link.get("item"),
                "label": link.get("label"),
                "name": link.get("name"),
                "size": link.get("size"),
                "matter": None,
                "resolved": False,
                "created": now,
                "rank": 0,
                "link": link,
            }
        if not r.get("resolved"):
            mid, final = self._resolve(r.get("link") or {}, now)
            if not final:
                return "wait"
            r.update(matter=mid, resolved=True)
            r.pop("link", None)
            await asyncio.to_thread(FI.finish_link, self.home, hid, self.caller)
        self.rows[hid] = r
        if not r.get("matter"):
            await self._save()
            return "plain"
        kind = ev.get("kind")
        fid = int(ev.get("file_id") or 0)
        if fid:
            r["file_id"] = fid
        if RANK.get(kind, 0) >= int(r.get("rank") or 0):
            r["rank"] = RANK.get(kind, 0)
            r["kind"] = kind
            if kind == "landed":
                r["size"] = ev.get("size", r.get("size"))
            elif kind in ("proposal", "needs_category_approval"):
                r["proposed"] = ev.get("proposed") or {}
            elif kind == "filed":
                r.update({k: ev.get(k) for k in ("path", "category", "subject", "title")})
            elif kind == "duplicate":
                r["dup"] = {k: ev.get(k) for k in ("status", "filed_at", "path", "category")}
            elif kind == "failed":
                r["error"] = ev.get("error")
        self._link_file(r)
        await self._tag(r)
        if r.get("matter"):
            self._touch(int(r["matter"]))
        await self._save()
        return "done"

    # ---- periodic: refused-file notes, tag retries, pruning ---------------------------------------

    async def tick(self) -> int:
        await self._loaded()
        now = time.time()
        n = 0
        notes = await asyncio.to_thread(FI.refused_notes, self.home, self.caller)
        changed = False
        for path, link in notes:
            mid, final = self._resolve(link, now)
            if not final:
                continue
            if mid is not None:
                key = path.stem
                name = str(link.get("name") or "attachment")[:200]
                why = str(link.get("reason") or "refused")[:200]
                try:
                    M.Matters(self.db).add_event(
                        mid,
                        actor=ACTOR,
                        origin=f"{link.get('channel') or 'file'}:{link.get('item') or ''}"[:120],
                        text=f"Attachment {name} was not saved: {why}.",
                    )
                except M.NotFound:
                    mid = None
                if mid is not None:
                    self.rows[key] = {
                        "hid": key,
                        "matter": mid,
                        "resolved": True,
                        "name": name,
                        "size": link.get("size"),
                        "kind": "refused",
                        "rank": RANK["refused"],
                        "reason": why,
                        "created": now,
                    }
                    self._touch(mid)
                    changed = True
            else:
                log.info(
                    "file %s not saved (%s) and no matter to note it on", link.get("name"), link.get("reason")
                )
            await asyncio.to_thread(FI.finish_link, self.home, path, self.caller)
            n += 1
        for r in self.rows.values():  # tags that waited for harbor-files
            if r.get("matter") and r.get("file_id") and not r.get("tagged"):
                await self._tag(r)
                changed = changed or bool(r.get("tagged"))
        if now - self._last_prune > 3600:
            self._last_prune = now
            cutoff = now - KEEP_DAYS * 86400
            old = [k for k, r in self.rows.items() if float(r.get("created") or 0) < cutoff]
            for k in old:
                del self.rows[k]
            changed = changed or bool(old)
            await asyncio.to_thread(FI.prune_links, self.home, self.caller)
        if changed:
            await self._save()
        return n

    # ---- buttons -----------------------------------------------------------------------------------

    async def on_callback(self, update) -> None:
        q = update.callback_query
        msg = q.message
        uid = q.from_user.id if q.from_user else None
        if (
            uid != self.gw.authorized_user_id
            or msg is None
            or msg.chat.type != "private"
            or msg.chat.id != uid
        ):
            self.db.audit(
                f"telegram:{uid}", "matter_files.callback", "refused", metadata={"data": str(q.data)[:40]}
            )
            await self.gw.bot.answer_callback_query(q.id, text="Not allowed.")
            return
        parts = (q.data or "").split(":")
        if len(parts) != 3 or parts[1] not in OPS or not (parts[2].isascii() and parts[2].isdigit()):
            await self.gw.bot.answer_callback_query(q.id, text="Unknown button.")
            return
        await self._loaded()
        async with self.files._lock:  # same lock as the files desk: one change per file at a time
            note = await self._button(parts[1], int(parts[2]), msg)
            await self._save()
        try:
            await self.gw.bot.answer_callback_query(q.id, text=(note or "")[:190] or None)
        except Exception as e:  # noqa: BLE001 - a lost toast must not lose the change
            log.info("answerCallbackQuery failed: %s", type(e).__name__)
        await self.gw.matters.deliver()
        await self.gw.flush_outbox()

    async def _button(self, op: str, fid: int, msg) -> str:
        key, r = self.by_file(fid)
        if r is None:
            return "This file is no longer on a matter card."
        try:
            if op == "y":
                res = await self.files.client.decide(fid, "accept")
                r["kind"] = "filed" if res.get("status") == "filed" else "filing"
                r["rank"] = RANK[r["kind"]]
                if r["kind"] == "filed":
                    await self._refresh(r, fid)
                self.db.audit(
                    f"telegram:{self.gw.authorized_user_id}",
                    "matter_files.accept",
                    "ok",
                    entity=f"file:{fid}",
                )
                self._touch(int(r["matter"]))
                return "Filed." if r["kind"] == "filed" else "Filing..."
            return await self._change(key, r, fid, msg)
        except FilesUnavailable:
            return "File service not responding; try again in a minute."
        except FilesRefused as e:
            if e.status == 409:
                await self._refresh(r, fid)
                self._touch(int(r["matter"]))
            return f"Not done: {e.detail}"[:190]

    async def _refresh(self, r: dict, fid: int) -> None:
        try:
            f = await self.files.client.get(fid)
        except (FilesUnavailable, FilesRefused):
            return
        if f.get("status") == "filed":
            r.update(kind="filed", rank=RANK["filed"], path=f.get("final_path"), category=f.get("category"))

    async def _change(self, key: str, r: dict, fid: int, msg) -> str:
        """[Change]: post the regular file card (proposal with [Yes] [Change] [Not now]) right under
        the matter card, in the same topic. From there everything works as for an upload, and the
        events keep this row in step (the files desk hands them here first)."""
        hid = r.get("hid") or key
        card = self.files.store.get(hid)
        if card is None:
            card = {
                "hid": hid,
                "chat_id": msg.chat.id,
                "thread_id": msg.message_thread_id,
                "name": r.get("name") or f"file {fid}",
                "size": r.get("size"),
                "file_id": fid,
                "rank": 2,
                "kind": "proposal" if r.get("kind") == "proposal" else "landed",
                "proposed": r.get("proposed") or {},
                "project": None,
                "msg_id": None,
                "outbound_id": None,
            }
        else:
            card["msg_id"] = None  # a fresh message under the matter card
        self.files.store.put(hid, card)
        await self.files._show(hid, card, new=True)
        await asyncio.to_thread(self.files.store.save)
        return "Choose the folder on the file card below."
