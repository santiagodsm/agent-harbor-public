"""/reprocess (W18, task 0052; FP sections 3.2, 5, decision 11). Replaces W9's 501.

`POST /v1/files/<id>/reprocess` (and the catalog tool's `files_reprocess`) only QUEUES a request
(`reprocess_request`); the service loop runs one per tick on its own thread, never in the API
thread and never on an asyncio loop. Scope-checked like every call (another scope = 404).

Two modes, chosen by the file's state:
- `lane` (a file still waiting: landed, processing, proposed, awaiting_confirm; or failed with its
  inbox copy still there): open enrichment requests are closed as `skipped`, the file goes back
  to `landed`, rules run again and then its lane (W9 PDF/image) as for a new file. A new
  proposal follows (or, past the threshold, auto-filing). Types without a lane stay `landed` for
  the owner's choice.
- `refresh` (a filed PDF or image): the filed copy is copied to staging (decrypted there first if
  it is `.age`, which needs the private key: "not available yet" without it), the lane's local
  step runs, and an enrichment request with purpose `refresh` goes to the worker. Its verdict
  updates title, summary, model tags, entities and text IN PLACE (never the category, subfolder
  or location), keeps the previous derived rows marked superseded (FP decision 11), rewrites the
  `.meta.json` sidecar and reindexes search. A verdict that says "sensitive" marks the file
  sensitive; the service then encrypts it (secure.encrypt_backlog). Caption "private" and the
  untrusted-source switch apply exactly as in the lane: no model call, nothing to refresh.

Integration (wave B): every lane, not only PDF/image.
- W19 sheet/office/video: routed with `runner.lane_of` (the same routing as the lane itself).
  Lane mode re-runs `Lanes.start`; refresh re-runs the lane's local step (`more.run`, no audio
  re-extraction for a video: the refresh reads its keyframe) and sends the real lane name.
- W17 audio: lane mode resets the audio lane (job row + state file) once it is idle, so its next
  tick starts the file again from the inbox copy (probe, speech/music, transcription, summary).
  Refresh re-sends the STORED transcript (file_text) as a text request (`text_kind` transcript,
  lane 'audio', purpose refresh, normal `r<id>` exchange); no re-transcription. Its verdict never
  replaces the transcript with Claude's text. A video's soundtrack is not reprocessed on its own.
"""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
from pathlib import Path, PurePosixPath

from agent_harbor.files import catalog, crypto, secure
from agent_harbor.files import exit as fexit
from agent_harbor.files.callers import Caller
from agent_harbor.files.homedata import DriveUnavailable
from agent_harbor.files.lanes import audio_runner, image, more, pdf, policy
from agent_harbor.files.lanes import runner as lr
from agent_harbor.files.lanes import verdict as fverdict
from agent_harbor.files.pipeline import Pipeline
from agent_harbor.files.resources import ResourceBusy

log = logging.getLogger("agent_harbor.files.reprocess")

LANE_STATES = ("landed", "processing", "proposed", "awaiting_confirm")
# task 0143b: no per-hour count cap on reprocess requests (was 20 an hour for agents). One open
# request per file (the dedupe below) stays: a second ask for the same file returns the open one.


class ReprocessError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def mode_for(f) -> str:
    if f["status"] == secure.HELD_STATUS and f["hold_reason"]:
        # review fix wave B (1): a held file is decided; it is filed (encrypted) once the key is there
        raise ReprocessError("held until the encryption key is set up; it is filed by itself then")
    if f["status"] in LANE_STATES or (f["status"] == "failed" and f["inbox_path"]):
        return "lane"
    if f["status"] == "filed":
        if _lane(f) is None:
            raise ReprocessError(f"no lane reads {f['detected_type'] or 'this type'} files yet")
        return "refresh"
    raise ReprocessError(f"file is {f['status']}; nothing to reprocess")


def _lane(f) -> str | None:
    """Integration (wave B): pdf | image | sheet | office | video (W9/W19) | audio (W17) | None."""
    lane = lr.lane_of(f)
    if lane is None and audio_runner.is_audio_file(f):
        return "audio"
    return lane


def _reset_audio(p: Pipeline, file_id: int) -> None:
    """Make the audio lane start this file again: drop its job row and state file. Refused while
    the lane is still working on it (a transcription or summary in flight, an open question)."""
    job = p.db.one("SELECT status FROM job WHERE file_id = ? AND stage = ?", (file_id, audio_runner.STAGE))
    if job is not None and job["status"] not in audio_runner.FINAL:
        raise ReprocessError("the audio lane is still working on this file")
    with p.db.tx() as c:
        c.execute("DELETE FROM job WHERE file_id = ? AND stage = ?", (file_id, audio_runner.STAGE))
    (Path(p.cfg.home) / "data" / "audio-lane" / f"{int(file_id)}.json").unlink(missing_ok=True)


def request(p: Pipeline, caller: Caller, file_id: int) -> dict:
    """Queue a reprocess for `caller` (scope-checked). Idempotent while one is open."""
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    if f is None or not caller.allows(f["scope"]):
        raise ReprocessError("not found", 404)
    mode = mode_for(f)
    with p.db.tx() as c:
        open_ = c.execute(
            "SELECT request_id, mode FROM reprocess_request WHERE file_id = ? AND status IN ('pending',"
            " 'running') ORDER BY request_id DESC LIMIT 1",
            (file_id,),
        ).fetchone()
        if open_ is not None:
            return {"queued": True, "request_id": int(open_["request_id"]), "mode": open_["mode"]}
        cur = c.execute(
            "INSERT INTO reprocess_request (file_id, caller, mode, status, created_at) VALUES (?, ?, ?,"
            " 'pending', ?)",
            (file_id, caller.name, mode, p.db.now()),
        )
    return {"queued": True, "request_id": int(cur.lastrowid), "mode": mode}


def _finish(p: Pipeline, rid: int, status: str, reason: str | None = None) -> None:
    with p.db.tx() as c:
        c.execute(
            "UPDATE reprocess_request SET status = ?, reason = ?, finished_at = ? WHERE request_id = ?",
            (
                status,
                (reason or None) and reason[:500],
                p.db.now() if status in ("done", "failed") else None,
                rid,
            ),
        )


def run_pending(p: Pipeline, lanes: lr.Lanes, limit: int = 1) -> int:
    """Run up to `limit` queued requests (service loop). DriveUnavailable propagates (retry)."""
    n = 0
    for r in p.db.query(
        "SELECT * FROM reprocess_request WHERE status = 'pending' ORDER BY request_id LIMIT ?", (limit,)
    ):
        rid, fid = int(r["request_id"]), int(r["file_id"])
        _finish(p, rid, "running")
        try:
            res = _run_lane(p, lanes, fid) if r["mode"] == "lane" else _start_refresh(p, lanes, fid)
        except DriveUnavailable:
            _finish(p, rid, "pending")
            raise
        except ReprocessError as e:
            _finish(p, rid, "failed", str(e))
            continue
        except Exception as e:  # noqa: BLE001 - one bad request must not stop the loop
            log.exception("reprocess of file %s failed", fid)
            _finish(p, rid, "failed", f"error: {e}")
            continue
        if res in ("retry", "busy"):
            _finish(p, rid, "pending", f"waiting ({res})")
            break
        _finish(p, rid, "done", res)
        n += 1
    return n


# ---- lane mode ---------------------------------------------------------------------------------


def _close_open_requests(p: Pipeline, lanes: lr.Lanes, file_id: int) -> None:
    for r in p.db.query(
        "SELECT request_id FROM enrich_request WHERE file_id = ? AND status IN ('pending', 'claimed')",
        (file_id,),
    ):
        name = lr.request_name(int(r["request_id"]), file_id)
        for d in ("pending", "claimed"):
            (lanes.root / d / name).unlink(missing_ok=True)
        lanes._finish_request(int(r["request_id"]), "skipped", "superseded by /reprocess")


def _run_lane(p: Pipeline, lanes: lr.Lanes, file_id: int) -> str:
    with p.work_lock:
        f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
        if f is None:
            raise ReprocessError("not found", 404)
        if mode_for(f) != "lane":
            raise ReprocessError(f"file is {f['status']} now")
        lane = _lane(f)
        if lane == "audio":
            _reset_audio(p, file_id)  # before the status change: refused while it is busy
        _close_open_requests(p, lanes, file_id)
        now = p.db.now()
        with p.db.tx() as c:
            c.execute(
                "UPDATE file SET status = 'landed', last_error = NULL, attempts = 0, updated_at = ?"
                " WHERE file_id = ?",
                (now, file_id),
            )
            c.execute(
                "UPDATE job SET status = 'waiting', error = NULL WHERE file_id = ? AND stage = 'lane'",
                (file_id,),
            )
    if fexit.classify_after_land(p, file_id):
        return "rule"
    if lane == "audio":
        return "landed (the audio lane starts it again on its next tick)"
    if lane is not None:
        return lanes.start(file_id)
    return "landed (no lane for this type: waiting for your choice)"


# ---- refresh mode ------------------------------------------------------------------------------


def _staging_copy(p: Pipeline, f, work: Path, src: Path) -> None:
    if f["encrypted"]:
        secure.decrypt_to(p, f, src, tag="r")
    else:
        p.homedata.copy_out(
            PurePosixPath(f["final_path"]), src, f["sha256"], int(f["size"]), tag=f"r{int(f['file_id'])}"
        )


def _start_refresh(p: Pipeline, lanes: lr.Lanes, file_id: int) -> str:
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (file_id,))
    if f is None or f["status"] != "filed" or not f["final_path"]:
        raise ReprocessError("the file is not filed")
    if p.db.one(
        "SELECT 1 FROM enrich_request WHERE file_id = ? AND status IN ('pending', 'claimed')", (file_id,)
    ):
        raise ReprocessError("an enrichment of this file is already running")
    lane = _lane(f)
    if lane is None:
        raise ReprocessError(f"no lane reads {f['detected_type'] or 'this type'} files yet")
    srcs = p.db.query("SELECT * FROM file_source WHERE file_id = ? ORDER BY source_id", (file_id,))
    first = srcs[0] if srcs else None
    trusted = first is not None and policy.is_trusted(first["channel"], first["sender_id"])
    if policy.is_private([s["caption"] for s in srcs]):
        raise ReprocessError("the caption says private: it is never sent to Claude")
    if not trusted and not policy.untrusted_enrich_open(p.cfg.home, lanes.pinned):
        raise ReprocessError("untrusted source and the enrichment switch is off")
    work = lanes.staging / str(file_id)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, mode=0o700)
    if lane == "audio":
        return _refresh_audio(p, lanes, f, work, trusted, first)
    if lane == "pdf":
        ext = "pdf"
    elif lane == "image":
        ext = lr._IMAGE_EXT.get(f["mime"] or "", "img")
    else:
        ext = more.staging_ext(f["mime"], f["ext"])
    src = work / f"original.{ext}"
    try:
        _staging_copy(p, f, work, src)
    except (crypto.KeyUnavailable, crypto.CryptoUnavailable) as e:
        shutil.rmtree(work, ignore_errors=True)
        raise ReprocessError(f"not available yet: {e}") from e
    except DriveUnavailable:
        shutil.rmtree(work, ignore_errors=True)
        return "retry"
    except (OSError, crypto.CryptoError) as e:
        shutil.rmtree(work, ignore_errors=True)
        raise ReprocessError(f"could not read the filed copy: {e}") from e
    gate = p.gate.heavy(max_wait_s=1, poll_s=1) if p.gate is not None else contextlib.nullcontext()
    try:
        with gate:
            if lane == "pdf":
                out = pdf.run(src, work, lanes.runner)
                mode, text, the_input = out.mode, out.text, (src if out.mode == "pdf" else None)
            elif lane == "image":
                out = image.run(src, work, f["mime"], lanes.runner)
                mode, text, the_input = ("image" if out.input else "none"), "", out.input
            else:  # W19: the lane's own local step; a video's audio is not extracted again
                out = more.run(lane, src, work, f, p.cfg.home, lanes.runner, want_audio=False)
                mode, text, the_input = out.mode, out.text, out.input
    except ResourceBusy:
        shutil.rmtree(work, ignore_errors=True)
        return "busy"
    if mode == "none":
        shutil.rmtree(work, ignore_errors=True)
        raise ReprocessError("no readable text or image for Claude")
    if text:
        (work / "text.txt").write_text(text, encoding="utf-8")
    pages = getattr(out, "pages", None)
    return _queue_refresh(p, lanes, f, work, lane, mode, text, the_input, trusted, first, pages)


def _refresh_audio(p: Pipeline, lanes: lr.Lanes, f, work: Path, trusted: bool, first) -> str:
    """Audio refresh: the stored transcript goes back to the worker (no re-transcription). None
    is stored for a sensitive or private file or one without speech: nothing to refresh then."""
    row = p.db.one("SELECT content FROM file_text WHERE file_id = ? AND kind = 'text'", (int(f["file_id"]),))
    text = row["content"] if row is not None else ""
    if not text.strip():
        shutil.rmtree(work, ignore_errors=True)
        raise ReprocessError("no stored transcript to summarize again")
    (work / "text.txt").write_text(text, encoding="utf-8")
    return _queue_refresh(p, lanes, f, work, "audio", "text", text, None, trusted, first, None)


def _queue_refresh(
    p: Pipeline,
    lanes: lr.Lanes,
    f,
    work: Path,
    lane: str,
    mode: str,
    text: str,
    the_input,
    trusted,
    first,
    pages,
) -> str:
    file_id = int(f["file_id"])
    model = lr.enrich_model()  # FP decision 7; task 0077: the model policy
    rid = lanes._new_request(file_id, lane, mode, model, trusted, "pending", "refresh")
    with p.db.tx() as c:
        c.execute("UPDATE enrich_request SET purpose = 'refresh' WHERE request_id = ?", (rid,))
    cats = [r["path"] for r in p.db.query("SELECT path FROM category WHERE level = 1 ORDER BY path")]
    req = {
        "v": lr.REQUEST_VERSION,
        "request_id": rid,
        "file_id": file_id,
        "lane": lane,
        "mode": mode,
        "model": model,
        "trusted": trusted,
        "input": str(the_input) if mode in ("pdf", "image") else None,
        "text": str(work / "text.txt") if mode == "text" else None,
        "text_budget": lr.TEXT_BUDGET,
        "categories": cats,
        "caption": (first["caption"] if trusted and first is not None else None),
        "original_name": f["original_name"],
        "mime": f["mime"],
        "type_mismatch": bool(f["type_mismatch"]),
        "pages": pages,
    }
    if lane == "audio":  # the worker frames it as a speech-to-text transcript (W17 prompt)
        req["text_kind"] = "transcript"
    body = json.dumps(req, ensure_ascii=False, sort_keys=True).encode()
    try:
        lr._write_atomic(work / "request.json", body)
        lr._write_atomic(lanes._dir("pending") / lr.request_name(rid, file_id), body)
    except OSError as e:
        lanes._finish_request(rid, "failed", f"could not write the request: {e}")
        shutil.rmtree(work, ignore_errors=True)
        raise ReprocessError("could not queue the enrichment") from e
    return "requested"


def apply_refresh(lanes: lr.Lanes, row, data: dict) -> str:
    """A verdict for a `refresh` request (called from Lanes.apply). Updates the filed file's
    catalog fields in place. Returns the request's new status."""
    p = lanes.p
    rid, fid = int(row["request_id"]), int(row["file_id"])
    f = p.db.one("SELECT * FROM file WHERE file_id = ?", (fid,))
    if f is None or f["status"] != "filed":
        lanes._finish_request(rid, "skipped", "the file is no longer filed", data)
        lanes._cleanup(fid)
        return "skipped"
    cats = [r["path"] for r in p.db.query("SELECT path FROM category WHERE level = 1")]
    try:
        if data.get("ok") is not True:
            raise fverdict.VerdictError(str(data.get("error") or "the worker reported a failure"))
        v = fverdict.validate(data.get("verdict"), cats)
    except fverdict.VerdictError as e:
        lanes._finish_request(rid, "failed", f"refresh: {e}"[:500], data)
        lanes._cleanup(fid)
        return "failed"
    lane_text = lanes._lane_text(fid)
    if row["lane"] == "audio":
        # integration (wave B): the transcript stays as W17 stored it; Claude's text never replaces it
        v_store, lane_text = dict(v, text=""), ""
    else:
        v_store = v
    now = p.db.now()
    sensitive = f["sensitivity"] == "sensitive" or bool(v["sensitive"])
    with p.db.tx() as c:
        c.execute(
            "UPDATE file SET title = COALESCE(?, title), summary = COALESCE(?, summary), doc_date ="
            " COALESCE(doc_date, ?), sensitivity = ?, updated_at = ? WHERE file_id = ?",
            (
                v["title"] or None,
                v["summary"] or None,
                v["doc_date"] or None,
                "sensitive" if sensitive else "normal",
                now,
                fid,
            ),
        )
        # model tags are replaced; tags a human or a rule set stay
        c.execute("DELETE FROM file_tag WHERE file_id = ? AND source = 'model'", (fid,))
        for t in v["tags"]:
            c.execute("INSERT INTO tag (name) VALUES (?) ON CONFLICT(name) DO NOTHING", (t,))
            tid = c.execute("SELECT tag_id FROM tag WHERE name = ?", (t,)).fetchone()[0]
            c.execute(
                "INSERT OR IGNORE INTO file_tag (file_id, tag_id, source) VALUES (?, ?, 'model')", (fid, tid)
            )
        before = c.execute("SELECT COALESCE(MAX(derived_id), 0) FROM derived").fetchone()[0]
    lanes._store_verdict(fid, v_store, lane_text)
    with p.db.tx() as c:
        # FP decision 11: the previous summary/caption is kept, marked superseded by the new one
        new = c.execute(
            "SELECT MAX(derived_id) FROM derived WHERE file_id = ? AND kind IN ('summary', 'caption')"
            " AND derived_id > ?",
            (fid, before),
        ).fetchone()[0]
        if new is not None:
            c.execute(
                "UPDATE derived SET superseded_by = ? WHERE file_id = ? AND kind IN ('summary', 'caption')"
                " AND superseded_by IS NULL AND derived_id < ?",
                (new, fid, new),
            )
    if sensitive:
        lanes.scrub_sensitive()
    with p.db.tx() as c:
        catalog.reindex(c, fid)
    lanes._finish_request(rid, "done", None, data, verdict=v)
    lanes._cleanup(fid)
    try:  # the sidecar follows the catalog row (encrypted for .age files)
        final = PurePosixPath(f["final_path"])
        secure.write_meta(p, final, fexit._meta(p, fid, str(final)), bool(f["encrypted"]))
    except (DriveUnavailable, OSError, crypto.CryptoUnavailable, crypto.CryptoError) as e:
        log.warning("meta sidecar of file %s not rewritten after refresh: %s", fid, e)
    p.mark_dirty(f["scope"])
    p.emit("reprocessed", fid, {"title": v["title"], "summary": v["summary"], "scope": f["scope"]})
    return "done"
