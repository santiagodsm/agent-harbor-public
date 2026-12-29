"""Hand-off spool in, events out (FP section 3.2). Internal disk only.

In:  `<home>/spool/files-in/<caller>/<id>.json`, written as `.tmp-*` then renamed, so the service
     never reads half a file. After processing it moves to `done/` (or `bad/` with a reason file).
     The payload is referenced by `file`: a path under the caller's spool directory or under
     `<home>/tmp/` (where callers download), a regular file, never a symlink.
Out: `<home>/spool/files-out/<caller>/<file_id>-<kind>[-<key>].json`, same tmp + rename. Names are
     deterministic, so re-emitting after a restart overwrites instead of duplicating.

Hand-off format (version 1, UTF-8 JSON object, unknown keys ignored):
  v: 1                    required
  id: str                 required, unique per caller ([A-Za-z0-9._-], <= 80)
  caller: str             required, equals the directory name
  scope: str              optional, the caller's default scope when absent
  intent: str             archive | instruction (default archive)
  file: str               required, payload path (see above)
  source: object          optional: channel, bot, chat_id, topic_id, message_id, sender_id,
                          caption, received_at, original_name (strings, <= 2000 chars each)
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

VERSION = 1
MAX_JSON_BYTES = 64 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
SOURCE_KEYS = (
    "channel",
    "bot",
    "chat_id",
    "topic_id",
    "message_id",
    "sender_id",
    "caption",
    "received_at",
    "original_name",
)
EVENT_KINDS = (
    "landed",
    "proposal",
    "duplicate",
    "filed",
    "failed",
    "rejected",
    "needs_category_approval",
    "drive_not_responding",
    "held",  # W18: kept in the inbox until the encryption key exists (never filed in clear)
    "reprocessed",  # W18: /reprocess of a filed file refreshed its catalog fields
    # W17 audio lane: voice-note transcript, "song or speech?" question, transcriber not available
    "transcript",
    "audio_question",
    "audio_waiting",
)


class BadHandoff(ValueError):
    """The hand-off cannot be processed as written (moved to bad/, never retried)."""


@dataclass
class Handoff:
    id: str
    caller: str
    scope: str | None
    intent: str
    file: Path
    source: dict = field(default_factory=dict)
    json_path: Path | None = None

    @property
    def original_name(self) -> str:
        return str(self.source.get("original_name") or self.file.name)


def _allowed_payload_roots(spool_in: Path, tmp_dir: Path, caller: str) -> tuple[Path, ...]:
    return ((spool_in / caller).resolve(), tmp_dir.resolve())


def parse(data: dict, caller_dir: str, spool_in: Path, tmp_dir: Path) -> Handoff:
    if not isinstance(data, dict) or data.get("v") != VERSION:
        raise BadHandoff("not a version-1 hand-off")
    hid = data.get("id")
    if not isinstance(hid, str) or not ID_RE.match(hid):
        raise BadHandoff("bad id")
    if data.get("caller") != caller_dir:
        raise BadHandoff("caller does not match the spool directory")
    scope = data.get("scope")
    if scope is not None and not isinstance(scope, str):
        raise BadHandoff("bad scope")
    intent = data.get("intent", "archive")
    if intent not in ("archive", "instruction"):
        raise BadHandoff("bad intent")
    src = data.get("source") or {}
    if not isinstance(src, dict):
        raise BadHandoff("bad source")
    source = {}
    for k in SOURCE_KEYS:
        v = src.get(k)
        if v is None:
            continue
        if not isinstance(v, (str, int)) or len(str(v)) > 2000:
            raise BadHandoff(f"bad source.{k}")
        source[k] = str(v)
    f = data.get("file")
    if not isinstance(f, str) or not f or "\x00" in f:
        raise BadHandoff("bad file")
    p = Path(f)
    if not p.is_absolute():
        p = spool_in / caller_dir / p
    payload = check_payload(p, caller_dir, spool_in, tmp_dir)
    return Handoff(id=hid, caller=caller_dir, scope=scope, intent=intent, file=payload, source=source)


def check_payload(p: Path, caller: str, spool_in: Path, tmp_dir: Path) -> Path:
    """The payload must sit under the caller's spool dir or <home>/tmp, and be a regular file.
    A symlink is refused (it could point at any file the service can read)."""
    try:
        st = os.lstat(p)
    except FileNotFoundError as e:
        raise BadHandoff("payload file missing") from e
    if not stat.S_ISREG(st.st_mode):
        raise BadHandoff("payload is not a regular file")
    real = p.resolve()
    if not any(real.is_relative_to(root) for root in _allowed_payload_roots(spool_in, tmp_dir, caller)):
        raise BadHandoff("payload outside the allowed directories")
    return real


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".tmp-{path.name}-{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_handoff(spool_in: Path, data: dict) -> Path:
    """Used by callers (and by the API's /v1/ingest) to drop a hand-off. Validates the id only;
    the service validates the rest when it reads it."""
    caller, hid = data.get("caller"), data.get("id")
    if not isinstance(caller, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", caller):
        raise BadHandoff("bad caller")
    if not isinstance(hid, str) or not ID_RE.match(hid):
        raise BadHandoff("bad id")
    path = spool_in / caller / f"{hid}.json"
    _write_atomic(path, json.dumps(data, ensure_ascii=False).encode())
    return path


def pending(spool_in: Path, caller: str, limit: int = 50) -> list[Path]:
    d = spool_in / caller
    if not d.is_dir():
        return []
    files = [p for p in d.iterdir() if p.suffix == ".json" and not p.name.startswith(".") and p.is_file()]
    files.sort(key=lambda p: (p.stat().st_mtime, p.name))
    return files[:limit]


def read_json(path: Path) -> dict:
    if path.stat().st_size > MAX_JSON_BYTES:
        raise BadHandoff("hand-off too large")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise BadHandoff(f"unreadable JSON: {e}") from e


def finish(path: Path, ok: bool, reason: str | None = None) -> None:
    """Move a processed hand-off to done/ or bad/ (with `<name>.reason` for bad)."""
    sub = path.parent / ("done" if ok else "bad")
    sub.mkdir(exist_ok=True, mode=0o700)
    if not ok and reason:
        (sub / f"{path.name}.reason").write_text(reason[:2000] + "\n")
    os.replace(path, sub / path.name)


def prune(spool_root: Path, keep_days: int, now: float | None = None) -> int:
    """Remove done/ and bad/ entries older than keep_days (spool_root = files-in or files-out)."""
    cutoff = (now or time.time()) - keep_days * 86400
    n = 0
    if not spool_root.is_dir():
        return 0
    for caller_dir in spool_root.iterdir():
        for sub in ("done", "bad"):
            d = caller_dir / sub
            if not d.is_dir():
                continue
            for p in d.iterdir():
                try:
                    if p.is_file() and p.stat().st_mtime < cutoff:
                        p.unlink()
                        n += 1
                except OSError:
                    pass
    return n


def emit(
    spool_out: Path, caller: str, kind: str, file_id: int, payload: dict, key: str | None = None
) -> Path:
    """Write one event for `caller` (rendered by the caller its own way; FP 3.2)."""
    if kind not in EVENT_KINDS:
        raise ValueError(f"unknown event kind {kind}")
    name = f"{int(file_id)}-{kind}" + (f"-{key}" if key else "") + ".json"
    body = {
        "v": VERSION,
        "kind": kind,
        "file_id": int(file_id),
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    body.update(payload)
    path = spool_out / caller / name
    _write_atomic(path, json.dumps(body, ensure_ascii=False, sort_keys=True).encode())
    return path
