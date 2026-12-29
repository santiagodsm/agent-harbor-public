"""Common front (FP section 4): validate the hand-off, hash, real type, dedupe per scope, land.

Idempotency (survives a crash or restart at any point):
- (caller, hand-off id) is unique in `file_source`. A hand-off seen again resumes its file from
  the recorded state instead of creating a second arrival.
- The file row is created (status `received`) before anything touches HomeData. Landing copies to
  `<inbox>.partial-<id>`, verifies the hash read back from HomeData, then renames; a copy that
  finished before a crash is recognised by its hash.
- The hand-off JSON leaves the spool (to done/) only after the file is landed or recognised as a
  duplicate; the caller's payload is deleted at the same point. Until then it is retried.
- HomeData missing or slow: the file stays `received`, the caller gets one `drive_not_responding`
  event (no receipt), and the next scan retries. Nothing is written to the internal disk instead.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from agent_harbor.files import callers, spool
from agent_harbor.files.exit import classify_after_land
from agent_harbor.files.homedata import DriveUnavailable, sha256_file
from agent_harbor.files.paths import ext_of, inbox_path, safe_name
from agent_harbor.files.pipeline import Pipeline

log = logging.getLogger("agent_harbor.files.front")

FILE_BIN = "/usr/bin/file"

# extension -> accepted MIME prefixes; a mismatch is recorded and shown in the proposal (FP 4.2)
EXPECTED_MIME = {
    "pdf": ("application/pdf",),
    "jpg": ("image/jpeg",),
    "jpeg": ("image/jpeg",),
    "png": ("image/png",),
    "heic": ("image/heic", "image/heif"),
    "gif": ("image/gif",),
    "txt": ("text/",),
    "md": ("text/",),
    "csv": ("text/", "application/csv"),
    "zip": ("application/zip",),
    "mp3": ("audio/mpeg",),
    "m4a": ("audio/", "video/mp4"),
    "wav": ("audio/",),
    "mp4": ("video/mp4", "audio/mp4"),
    "mov": ("video/quicktime",),
    "docx": ("application/vnd.openxmlformats-officedocument", "application/zip"),
    "xlsx": ("application/vnd.openxmlformats-officedocument", "application/zip"),
}


def detect_type(path: Path) -> tuple[str | None, str]:
    """`file --mime-type` on the content (internal disk copy, fixed system binary, timeout)."""
    mime = None
    try:
        out = subprocess.run(
            [FILE_BIN, "--mime-type", "-b", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if out.returncode == 0 and "/" in out.stdout:
            mime = out.stdout.strip()[:100]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return mime, coarse_type(mime)


def coarse_type(mime: str | None) -> str:
    m = mime or ""
    if m == "application/pdf":
        return "pdf"
    for prefix, kind in (("image/", "image"), ("audio/", "audio"), ("video/", "video"), ("text/", "text")):
        if m.startswith(prefix):
            return kind
    if "spreadsheet" in m or m in ("application/vnd.ms-excel",):
        return "spreadsheet"
    if "officedocument" in m or m in ("application/msword", "application/rtf"):
        return "office"
    if m in ("application/zip", "application/gzip", "application/x-tar"):
        return "archive"
    return "other"


def type_mismatch(ext: str, mime: str | None) -> bool:
    expected = EXPECTED_MIME.get(ext)
    if not expected or not mime:
        return False
    return not any(mime.startswith(e) for e in expected)


def _remove_payload(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("could not remove payload %s", path)


def process_handoff(p: Pipeline, json_path: Path, caller_dir: str) -> str:
    """Process one hand-off file. Returns: landed | duplicate | resumed | bad | retry."""
    cfg = p.cfg
    try:
        data = spool.read_json(json_path)
        if not isinstance(data, dict):
            raise spool.BadHandoff("not a JSON object")
        hid = data.get("id")
        # Resume first: a hand-off we already recorded may have had its payload removed already.
        if isinstance(hid, str) and data.get("caller") == caller_dir:
            row = p.db.one(
                "SELECT file_id, is_duplicate FROM file_source WHERE caller = ? AND handoff_id = ?",
                (caller_dir, hid),
            )
            if row is not None:
                return _resume(p, json_path, int(row["file_id"]), bool(row["is_duplicate"]), data)
        h = spool.parse(data, caller_dir, cfg.spool_in, cfg.tmp_dir)
        caller = callers.get(p.db, caller_dir)
        scope = callers.check_scope(caller, h.scope or caller.default_scope)
    except (spool.BadHandoff, callers.CallerError, OSError) as e:
        log.warning("hand-off %s refused: %s", json_path.name, e)
        if isinstance(e, callers.CallerError):
            p.emit(
                "failed",
                0,
                {"error": str(e), "handoff": json_path.stem},
                caller=caller_dir,
                key=json_path.stem,
            )
        try:
            spool.finish(json_path, ok=False, reason=str(e))
        except OSError:
            log.exception("could not move %s to bad/", json_path)
        return "bad"

    size = h.file.stat().st_size
    if size > cfg.max_file_bytes:
        p.emit("failed", 0, {"error": "file too large", "handoff": h.id}, caller=caller_dir, key=h.id)
        spool.finish(json_path, ok=False, reason=f"file too large ({size} bytes)")
        return "bad"
    sha = sha256_file(h.file)  # internal disk
    mime, kind = detect_type(h.file)
    original = h.original_name[:255]
    ext = ext_of(original)
    now = p.db.now()
    src = h.source
    with p.db.tx() as c:
        existing = c.execute(
            "SELECT file_id FROM file WHERE scope = ? AND sha256 = ?", (scope, sha)
        ).fetchone()
        if existing:
            file_id, dup = int(existing["file_id"]), True
        else:
            cur = c.execute(
                "INSERT INTO file (scope, sha256, size, mime, detected_type, ext, type_mismatch,"
                " original_name,"
                " safe_name, staging_path, status, received_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'received', ?, ?)",
                (
                    scope,
                    sha,
                    size,
                    mime,
                    kind,
                    ext,
                    int(type_mismatch(ext, mime)),
                    original,
                    safe_name(original),
                    str(h.file),
                    now,
                    now,
                ),
            )
            file_id, dup = int(cur.lastrowid), False
            c.execute(
                "INSERT INTO job (file_id, stage, status, attempts, started_at) VALUES (?, 'land',"
                " 'running', 0, ?)",
                (file_id, now),
            )
        c.execute(
            "INSERT INTO file_source (file_id, caller, handoff_id, channel, bot, chat_id, topic_id,"
            " message_id,"
            " sender_id, caption, intent, original_name, is_duplicate, received_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                file_id,
                caller_dir,
                h.id,
                src.get("channel"),
                src.get("bot"),
                src.get("chat_id"),
                src.get("topic_id"),
                src.get("message_id"),
                src.get("sender_id"),
                src.get("caption"),
                h.intent,
                original,
                int(dup),
                src.get("received_at") or now,
            ),
        )
    if dup:
        return _finish_duplicate(p, json_path, file_id, caller_dir, h.id, h.file)
    return _land_and_finish(p, json_path, file_id, h.file)


def _resume(p: Pipeline, json_path: Path, file_id: int, is_dup: bool, data: dict) -> str:
    payload = None
    f = data.get("file")
    if isinstance(f, str) and f:
        try:
            payload = spool.check_payload(
                Path(f) if Path(f).is_absolute() else p.cfg.spool_in / json_path.parent.name / f,
                json_path.parent.name,
                p.cfg.spool_in,
                p.cfg.tmp_dir,
            )
        except spool.BadHandoff:
            payload = None
    if is_dup:
        return _finish_duplicate(p, json_path, file_id, json_path.parent.name, str(data.get("id")), payload)
    result = _land_and_finish(p, json_path, file_id, payload)
    return "resumed" if result == "landed" else result


def _finish_duplicate(
    p: Pipeline, json_path: Path, file_id: int, caller: str, hid: str, payload: Path | None
) -> str:
    f = p.db.one(
        "SELECT f.status, f.filed_at, f.final_path, c.path AS category FROM file f"
        " LEFT JOIN category c ON c.category_id = f.category_id WHERE f.file_id = ?",
        (file_id,),
    )
    p.emit(
        "duplicate",
        file_id,
        {
            "status": f["status"],
            "filed_at": f["filed_at"],
            "path": f["final_path"],
            "category": f["category"],
            "handoff": hid,  # W10: this arrival's id (the file's first arrival had another)
        },
        caller=caller,
        key=hid,
    )
    _remove_payload(payload)
    spool.finish(json_path, ok=True)
    return "duplicate"


def _land_and_finish(p: Pipeline, json_path: Path, file_id: int, payload: Path | None) -> str:
    try:
        state = land(p, file_id)
    except DriveUnavailable:
        return "retry"
    if state == "failed":
        _remove_payload(payload)
        spool.finish(json_path, ok=False, reason="could not land the file")
        return "bad"
    _remove_payload(payload)
    spool.finish(json_path, ok=True)
    if state == "landed":
        classify_after_land(p, file_id)
    return "landed"


def land(p: Pipeline, file_id: int) -> str:
    """Copy the payload into the HomeData inbox and verify it. Returns the file's state after:
    landed (just now), already (was past received), failed. Raises DriveUnavailable to retry."""
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    if f is None:
        return "failed"
    if f["status"] != "received":
        return "already"
    rel = inbox_path(f["scope"], f["received_at"][:10], file_id, f["safe_name"])
    staging = Path(f["staging_path"]) if f["staging_path"] else None
    try:
        if staging is not None and staging.is_file():
            p.homedata.copy_in(staging, rel, f["sha256"], f["size"], tag=str(file_id))
        elif p.homedata.sha256(rel, f["size"]) != f["sha256"]:
            # payload gone and no verified inbox copy: nothing left to land
            _fail(p, file_id, "land", "payload missing before it was saved")
            return "failed"
    except DriveUnavailable as e:
        _note_drive(p, file_id, "land", e)
        raise
    except OSError as e:
        _fail(p, file_id, "land", f"could not save to the inbox: {e}")
        return "failed"
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "UPDATE file SET status = 'landed', inbox_path = ?, landed_at = ?, staging_path = NULL,"
            " last_error = NULL, updated_at = ? WHERE file_id = ? AND status = 'received'",
            (str(rel), now, now, file_id),
        )
        c.execute(
            "UPDATE job SET status = 'done', attempts = attempts + 1, error = NULL, finished_at = ?"
            " WHERE file_id = ? AND stage = 'land'",
            (now, file_id),
        )
    p.emit(
        "landed",
        file_id,
        {
            "scope": f["scope"],
            "name": f["original_name"],
            "size": f["size"],
            "mime": f["mime"],
            "type_mismatch": bool(f["type_mismatch"]),
        },
    )
    return "landed"


def _note_drive(p: Pipeline, file_id: int, stage: str, e: Exception) -> None:
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "UPDATE file SET last_error = ?, updated_at = ? WHERE file_id = ?", (str(e)[:500], now, file_id)
        )
        c.execute(
            "UPDATE job SET status = 'waiting', attempts = attempts + 1, error = ? WHERE file_id = ? AND"
            " stage = ?",
            (str(e)[:500], file_id, stage),
        )
    # one event per file (deterministic name): the caller says "drive not responding", no receipt
    p.emit("drive_not_responding", file_id, {"message": "drive not responding"})


def _fail(p: Pipeline, file_id: int, stage: str, why: str) -> None:
    now = p.db.now()
    with p.db.tx() as c:
        c.execute(
            "UPDATE file SET status = 'failed', last_error = ?, updated_at = ? WHERE file_id = ?",
            (why[:500], now, file_id),
        )
        c.execute(
            "UPDATE job SET status = 'failed', attempts = attempts + 1, error = ?, finished_at = ?"
            " WHERE file_id = ? AND stage = ?",
            (why[:500], now, file_id, stage),
        )
    p.emit("failed", file_id, {"error": why})
