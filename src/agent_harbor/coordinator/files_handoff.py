"""Coordinator side of the file pipeline (W10, the design notes and 9).

The coordinator is a *caller* of `harbor-files`: it downloads a Telegram upload to the internal
disk, drops a hand-off in the spool and later renders the service's events as one Telegram card
per file. It never processes a file, never touches HomeData and never calls a model (CLAUDE.md
Rule 1). Of the `agent_harbor.files` package it imports ONLY `spool` (stdlib only); the other
modules can start processes and would break tests/test_phase1_rule1.py.

Everything here is blocking file I/O on the internal disk: the gateway calls it through
`asyncio.to_thread`, never on the event loop.

Layout (same app home as harbor-files, `FilesConfig`):
  <home>/tmp/telegram/<handoff>-<safe name>      downloaded payload (the service deletes it)
  <home>/spool/files-in/<caller>/<handoff>.json  hand-off (spool.write_handoff: tmp + rename)
  <home>/spool/files-out/<caller>/*.json         events back; moved to done/ once rendered
  <home>/data/files-cards.json                   card state: which Telegram message shows which
                                                 file (agent.sqlite has no table for it and W10
                                                 has no agent.sqlite migration number)
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.files import spool

DEFAULT_CALLER = "pilot"  # the name W11 registers for the personal bot (OPERATIONS 15)
DEFAULT_FILES_PORT = 8745  # harbor-files API, 127.0.0.1 only (files.settings)
TELEGRAM_DOWNLOAD_MAX = 20 * 1024 * 1024  # Bot API getFile limit (FP decision 13)
CARD_KEEP_DAYS = 30
_SLUG = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class FilesSettings:
    home: Path
    caller: str = DEFAULT_CALLER
    port: int = DEFAULT_FILES_PORT
    token: str | None = None  # the caller's API token (secrets.env HARBOR_FILES_TOKEN); None = API off

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.port)}"

    @property
    def spool_in(self) -> Path:
        return self.home / "spool" / "files-in"

    @property
    def spool_out(self) -> Path:
        return self.home / "spool" / "files-out"

    @property
    def download_dir(self) -> Path:
        # under <home>/tmp: harbor-files accepts payloads only there or in the caller's spool dir
        return self.home / "tmp" / "telegram"

    @property
    def events_dir(self) -> Path:
        return self.spool_out / self.caller

    @property
    def export_dir(self) -> Path:
        return self.events_dir / "export"

    @property
    def card_store(self) -> Path:
        return self.home / "data" / "files-cards.json"

    @classmethod
    def from_env(cls, home: Path, token: str | None, env=None) -> FilesSettings:
        """Invalid overrides fall back to the defaults (logged by nobody, never a start failure:
        a typo here must not stop the coordinator)."""
        env = os.environ if env is None else env
        kw: dict = {"home": home, "token": token or None}
        caller = env.get("HARBOR_FILES_CALLER", "")
        if re.fullmatch(r"[a-z][a-z0-9-]{1,39}", caller):
            kw["caller"] = caller
        port = env.get("HARBOR_FILES_PORT", "")
        if port.isdigit() and 1024 < int(port) < 65536:
            kw["port"] = int(port)
        return cls(**kw)


# ---- small text helpers ------------------------------------------------------------------------


def slug(text: str, max_len: int = 60) -> str:
    """Same rule as files.paths.slug (lowercase ASCII words joined by hyphens)."""
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return _SLUG.sub("-", t).strip("-")[:max_len].rstrip("-")


def safe_name(name: str) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    s = slug(stem, 80) or "file"
    e = slug(ext, 10).replace("-", "")
    return f"{s}.{e}" if e else s


def human_size(n: int | None) -> str:
    if n is None:
        return "size unknown"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def display_name(name: str) -> str:
    """A file name as shown in a card: no characters our markdown renderer would act on."""
    out = "".join("_" if ch in "*`[]<>" else ch for ch in (name or "file"))
    return out[:120]


def name_pattern(original: str) -> tuple[str, str]:
    """(name_like, ext) for an [Always] rule: the stem lowercased with digit runs as '*'
    ('Statement_Oct_2026.pdf' -> ('statement_oct_*', 'pdf')). An all-digit name gives ('', ext)."""
    base = (original or "").rsplit("/", 1)[-1]
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    like = re.sub(r"\d+", "*", stem.lower())
    like = re.sub(r"\*+", "*", like).strip()
    if not re.search(r"[a-z]", like):
        like = ""
    return like[:80], slug(ext, 10).replace("-", "")


# ---- hand-off ----------------------------------------------------------------------------------


def handoff_id(update_id: int) -> str:
    """Deterministic: a replayed Telegram update (recovery) writes the same hand-off again, and
    harbor-files resumes it by (caller, id) instead of filing the file twice."""
    return f"tg-{int(update_id)}"


def payload_path(s: FilesSettings, hid: str, name: str) -> Path:
    return s.download_dir / f"{hid}-{safe_name(name)}"


def write_handoff(
    s: FilesSettings, hid: str, payload: Path, scope: str, source: dict, intent: str = "archive"
) -> Path:
    """Drop the hand-off for a payload already downloaded under <home>/tmp. Atomic (spool)."""
    src = {k: str(v)[:2000] for k, v in source.items() if v is not None and k in spool.SOURCE_KEYS}
    data = {
        "v": spool.VERSION,
        "id": hid,
        "caller": s.caller,
        "scope": scope,
        "intent": intent,
        "file": str(payload),
        "source": src,
    }
    return spool.write_handoff(s.spool_in, data)


def remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


# ---- events back -------------------------------------------------------------------------------


def pending_events(s: FilesSettings, limit: int = 100) -> list[Path]:
    return spool.pending(s.spool_out, s.caller, limit=limit)


def read_event(path: Path) -> dict | None:
    """The event, or None when it is unreadable (it is then moved to bad/ by the caller)."""
    try:
        data = spool.read_json(path)
    except (spool.BadHandoff, OSError):
        return None
    if not isinstance(data, dict) or data.get("kind") not in spool.EVENT_KINDS:
        return None
    return data


def finish_event(path: Path, ok: bool = True, reason: str | None = None) -> None:
    try:
        spool.finish(path, ok, reason)
    except FileNotFoundError:
        pass


def event_age_s(path: Path) -> float:
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return 0.0


# ---- card state --------------------------------------------------------------------------------


class CardStore:
    """Which Telegram message shows which file, plus the little UI state of that card (pending
    category choice, rule question). One JSON file, rewritten atomically (tmp + fsync + rename) on
    every change; loaded once. Single writer: the coordinator's gateway (one process, one loop,
    calls serialized by the gateway's lock). Losing it only loses edit-in-place for old cards."""

    def __init__(self, path: Path):
        self.path = path
        self.cards: dict[str, dict] = {}
        self.loaded = False

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            cards = data.get("cards") if isinstance(data, dict) else None
            self.cards = {str(k): v for k, v in (cards or {}).items() if isinstance(v, dict)}
        except FileNotFoundError:
            self.cards = {}
        except (OSError, ValueError):
            # a damaged store is set aside, never silently overwritten
            try:
                os.replace(self.path, self.path.with_name(self.path.name + f".bad-{int(time.time())}"))
            except OSError:
                pass
            self.cards = {}
        self.loaded = True

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_name(f".{self.path.name}.tmp-{os.getpid()}")
        body = json.dumps({"v": 1, "cards": self.cards}, ensure_ascii=False, sort_keys=True).encode()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)

    def get(self, hid: str) -> dict | None:
        return self.cards.get(hid)

    def put(self, hid: str, card: dict) -> None:
        card.setdefault("created", time.time())
        card["updated"] = time.time()
        self.cards[hid] = card

    def by_file(self, file_id: int) -> tuple[str, dict] | tuple[None, None]:
        for hid, c in self.cards.items():
            if c.get("file_id") == int(file_id):
                return hid, c
        return None, None

    def by_message(self, chat_id: int, message_id: int) -> tuple[str, dict] | tuple[None, None]:
        for hid, c in self.cards.items():
            if c.get("chat_id") == chat_id and c.get("msg_id") == message_id:
                return hid, c
        return None, None

    def prune(self, keep_days: int = CARD_KEEP_DAYS, now: float | None = None) -> int:
        cutoff = (now or time.time()) - keep_days * 86400
        old = [h for h, c in self.cards.items() if float(c.get("updated") or 0) < cutoff]
        for h in old:
            del self.cards[h]
        return len(old)
