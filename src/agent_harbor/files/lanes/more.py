"""Spreadsheet, office and video lanes (W19, FP 2b): routing, real-format check, hand-off of the
audio track. The runner (runner.py) does the rest exactly as for PDF and image: staging copy on
the internal disk, resource gate, trust policy, file_enrich request, verdict, sidecars.

Routing is by the real type from the common front (`file --mime-type` on the content, FP 4.2),
plus the extension only where the content type is generic (CSV is `text/plain`, iWork packages are
`application/zip`). Inside the lane the format is checked again from the bytes (zip parts, OLE or
RTF magic), so a renamed file is read by what it is, and a mismatch is recorded in the meta row.

`enrich_request.lane` records the real lane ('sheet', 'office', 'video'). Integration (wave B):
files.sqlite 0004 widened the CHECK; before it these lanes stored the stand-ins 'pdf'/'image'
(rows written then keep them). The real lane is also in the request JSON (`lane`) and in the `meta`
derived row (`params.lane`).

Audio hand-off contract (version 1), for the audio lane (W17) to consume. Producer: this module.
  Enabled only while the consumer's directory `<home>/spool/audio-in/` exists (the consumer
  creates it). Nothing else is needed to switch it on or off.
  Payload:  `<home>/spool/audio-in/payload/v<file_id>.m4a` (AAC from avconvert, internal disk)
  Hand-off: `<home>/spool/audio-in/pending/v<file_id>.json` (tmp + rename), UTF-8 JSON:
    v: 1, kind: "video-audio", id: "v<file_id>", parent_file_id: int, parent_sha256: str,
    audio: absolute payload path, audio_sha256: str, audio_bytes: int, duration_s: float,
    original_name: str, created_at: ISO 8601
  The consumer owns the payload and the JSON from then on (moves/deletes them). It must attach its
  transcript to the parent file (derived rows of `parent_file_id`), never create a new file, and
  must recompute trust and the "private" caption from `file_source` of the parent with
  `lanes.policy` (the hand-off carries no trust flags on purpose). A hand-off left unconsumed for
  ORPHAN_DAYS is deleted by the producer so the internal disk does not fill up.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from agent_harbor.files.lanes import office, sheet, tools, video, zipxml

log = logging.getLogger("agent_harbor.files.lanes")

LANES = ("sheet", "office", "video")
HANDOFF_VERSION = 1
ORPHAN_DAYS = 14

# SQL fragment over `file f` that selects exactly what lane_for() routes (kept side by side)
CANDIDATE_SQL = (
    "(f.detected_type IN ('spreadsheet', 'office', 'video')"
    " OR (f.detected_type = 'text' AND (f.mime = 'text/rtf' OR f.ext IN ('csv', 'tsv')))"
    " OR (f.detected_type = 'archive' AND f.ext IN ('pages', 'numbers', 'key'))"
    " OR (f.detected_type = 'other' AND (f.mime = 'application/msword'"
    "   OR f.mime LIKE 'application/vnd.ms-excel%' OR f.mime LIKE 'application/vnd.ms-powerpoint%'"
    "   OR f.mime LIKE 'application/vnd.oasis.opendocument.%')))"
)


def lane_for(detected_type: str | None, mime: str | None, ext: str | None) -> str | None:
    t, m, e = detected_type or "", mime or "", (ext or "").lower()
    if t == "video":
        return "video"
    if t == "spreadsheet":
        return "sheet"
    if t == "office":
        return "sheet" if "spreadsheetml" in m else "office"
    if t == "text":
        if m == "text/rtf":
            return "office"
        return "sheet" if e in ("csv", "tsv") else None
    if t == "archive":
        return {"pages": "office", "key": "office", "numbers": "sheet"}.get(e)
    if t == "other":
        if m.startswith("application/vnd.ms-excel"):
            return "sheet"
        if (
            m == "application/msword"
            or m.startswith("application/vnd.ms-powerpoint")
            or m.startswith("application/vnd.oasis.opendocument.")
        ):
            return "office"
    return None


_EXT_BY_MIME = {
    "text/rtf": "rtf",
    "application/msword": "doc",
    "application/vnd.ms-excel": "xls",
    "application/vnd.ms-powerpoint": "ppt",
    "video/quicktime": "mov",
    "video/mp4": "mp4",
    "video/x-m4v": "m4v",
}


def staging_ext(mime: str | None, ext: str | None) -> str:
    """Extension of the staging copy. QuickLook and textutil look at it, so it follows the content
    type where that is specific; otherwise the original's (letters and digits only)."""
    m = mime or ""
    if m in _EXT_BY_MIME:
        return _EXT_BY_MIME[m]
    for key, val in (
        ("wordprocessingml", "docx"),
        ("spreadsheetml", "xlsx"),
        ("presentationml", "pptx"),
        ("opendocument.text", "odt"),
        ("opendocument.spreadsheet", "ods"),
        ("opendocument.presentation", "odp"),
    ):
        if key in m:
            return val
    e = (ext or "").lower()
    return e if e.isalnum() and 0 < len(e) <= 8 else "bin"


def sniff_format(src: Path, lane: str, mime: str | None, ext: str | None) -> str:
    """The format the lane reads, from the bytes. Sheet: csv|tsv|xlsx|preview. Office:
    doc|docx|odt|rtf|pptx|iwork|preview. Video: video."""
    if lane == "video":
        return "video"
    try:
        with open(src, "rb") as f:
            head = f.read(8)
    except OSError:
        return "preview"
    e = (ext or "").lower()
    if head[:4] == b"PK\x03\x04":
        try:
            with zipxml.open_zip(src) as zf:
                names = set(zf.namelist())
                mt = ""
                if "mimetype" in names:
                    mt = zipxml.read(zf, "mimetype", 200).decode("ascii", "replace").strip()
        except zipxml.BadContainer:
            return "preview"
        if "xl/workbook.xml" in names:
            return "xlsx"
        if "word/document.xml" in names:
            return "docx"
        if "ppt/presentation.xml" in names:
            return "pptx"
        if mt == "application/vnd.oasis.opendocument.text":
            return "odt"
        if "Index/Document.iwa" in names or "preview.jpg" in names or "Index.zip" in names:
            return "iwork"
        return "preview"
    if head[:8] == bytes.fromhex("d0cf11e0a1b11ae1"):  # OLE2: Word 97, Excel 97, PowerPoint 97
        return "doc" if (mime or "") == "application/msword" else "preview"
    if head[:5] == b"{\\rtf":
        return "rtf"
    if lane == "sheet" and (mime or "").startswith("text/"):
        return "tsv" if e == "tsv" else "csv"
    return "preview"


@dataclass
class LaneOut:
    mode: str  # text | image | none
    text: str
    input: Path | None
    facts: dict
    params: dict
    processor: str
    version: str
    schema: dict | None = None
    keyframe: dict | None = None
    audio: Path | None = None
    duration_s: float | None = field(default=None)


def run(
    lane: str,
    src: Path,
    workdir: Path,
    f,
    home: Path,
    runner: tools.Runner = tools.run,
    want_audio: bool | None = None,
) -> LaneOut:
    """Local step of a sheet/office/video file on its staging copy. `f` is the file row.
    `want_audio`: None = extract the video's audio track only while the audio lane's spool exists;
    False = never (integration (wave B): a /reprocess refresh re-reads the keyframe only)."""
    fmt = sniff_format(src, lane, f["mime"], f["ext"])
    name = f["original_name"] or src.name
    if lane == "video":
        if want_audio is None:
            want_audio = audio_spool(home).is_dir()
        out = video.run(src, workdir, want_audio=want_audio, runner=runner)
        m = out.meta
        facts = {
            "duration_s": m.duration_s,
            "width": m.width,
            "height": m.height,
            "exif_taken_at": m.created_at,
            "gps_lat": m.gps_lat,
            "gps_lon": m.gps_lon,
        }
        kf = {"source": "qlmanage", "at": "first frame QuickLook picks"} if out.input is not None else None
        return LaneOut(
            mode="image" if out.input is not None else "none",
            text="",
            input=out.input,
            facts=facts,
            params=dict(out.params, lane=lane, format=fmt),
            processor=video.PROCESSOR,
            version=video.VERSION,
            keyframe=kf,
            audio=out.audio,
            duration_s=m.duration_s,
        )
    if lane == "sheet" and fmt in ("csv", "tsv", "xlsx"):
        s = sheet.run(src, fmt, name)
        if s.ok:
            params = dict(s.params, lane=lane)
            return LaneOut("text", s.text, None, {}, params, sheet.PROCESSOR, sheet.VERSION, schema=s.schema)
        fmt = "preview"  # unreadable as a table: a picture of it is the next best thing
    o = office.run(src, fmt, workdir, runner)
    return LaneOut(o.mode, o.text, o.input, {}, dict(o.params, lane=lane), office.PROCESSOR, office.VERSION)


# ---- audio hand-off (contract in the module docstring) ------------------------------------------


def audio_spool(home: Path) -> Path:
    return Path(home) / "spool" / "audio-in"


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def handoff_audio(
    home: Path, f, audio: Path, duration_s: float | None, now: datetime | None = None
) -> Path | None:
    """Move the extracted track into the consumer's spool and write its hand-off. None if the
    consumer is gone or the write failed (the video itself is not affected)."""
    root = audio_spool(home)
    if not root.is_dir():
        return None
    fid = int(f["file_id"])
    try:
        (root / "payload").mkdir(mode=0o700, exist_ok=True)
        (root / "pending").mkdir(mode=0o700, exist_ok=True)
        dest = root / "payload" / f"v{fid}.m4a"
        os.replace(audio, dest)  # same internal disk: atomic
        body = {
            "v": HANDOFF_VERSION,
            "kind": "video-audio",
            "id": f"v{fid}",
            "parent_file_id": fid,
            "parent_sha256": f["sha256"],
            "audio": str(dest),
            "audio_sha256": _sha256(dest),
            "audio_bytes": dest.stat().st_size,
            "duration_s": duration_s,
            "original_name": str(PurePosixPath(f["original_name"] or "").name)[:255],
            "created_at": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        final = root / "pending" / f"v{fid}.json"
        tmp = final.with_name(f".tmp-{final.name}-{os.getpid()}")
        tmp.write_text(json.dumps(body, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, final)
        return final
    except OSError as e:
        log.warning("audio hand-off of file %s failed: %s", fid, e)
        return None


def prune_audio_orphans(home: Path, max_age_days: float = ORPHAN_DAYS) -> int:
    """Delete hand-offs (and payloads) nobody consumed in time. Only our own `v<id>` names."""
    root = audio_spool(home)
    if not root.is_dir():
        return 0
    cutoff = time.time() - max_age_days * 86400
    n = 0
    for sub, suffix in (("pending", ".json"), ("payload", ".m4a")):
        d = root / sub
        if not d.is_dir():
            continue
        for p in d.glob(f"v*{suffix}"):
            try:
                if p.is_file() and not p.is_symlink() and p.stat().st_mtime < cutoff:
                    p.unlink()
                    n += 1
            except OSError:
                continue
    return n
