"""Video lane, local step (W19, FP section 5). Stock macOS only; the video is never decoded in full.

- Metadata: a small reader of the MP4/QuickTime box structure (standard library). Only the `moov`
  box is read (seeking past `mdat`, however large): duration (mvhd), width/height (video tkhd),
  which tracks exist (hdlr `vide`/`soun`), creation date (mvhd, or Apple's
  `com.apple.quicktime.creationdate` key) and GPS (`©xyz` or `com.apple.quicktime.location.ISO6709`).
  Other containers (mkv, webm, avi): no metadata, catalog facts only.
- One keyframe: `qlmanage -t` (QuickLook decodes one frame near the start, not the file). It is the
  one image the restricted Claude session reads (mode image). The design's "up to 5 scene
  keyframes" needs ffmpeg or several files per request; both are out of scope here.
- Audio track: `avconvert --preset PresetAppleM4A` (decodes the audio only) into an `.m4a`, only
  when the consumer of the audio hand-off exists (more.py) and the video is at most
  MAX_AUDIO_S long. The track then goes to the audio lane through that hand-off, never directly.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_harbor.files.lanes import office, tools

PROCESSOR = "harbor-video"
VERSION = "1"
MAX_MOOV_BYTES = 64 * 1024 * 1024
MAX_BOXES = 10_000
MAX_AUDIO_S = 4 * 3600  # longer videos: no audio hand-off (recorded in params)
_EPOCH_1904 = datetime(1904, 1, 1, tzinfo=UTC)
_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"udta", b"edts", b"dinf", b"stbl"}
_ISO6709 = re.compile(r"^([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)")


@dataclass
class VideoMeta:
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    has_video: bool = False
    has_audio: bool = False
    created_at: str | None = None  # ISO 8601
    gps_lat: float | None = None
    gps_lon: float | None = None
    brand: str | None = None


@dataclass
class VideoOut:
    meta: VideoMeta
    input: Path | None  # the keyframe image for Claude, or None
    audio: Path | None  # extracted audio track for the hand-off, or None
    params: dict = field(default_factory=dict)


# ---- MP4 / QuickTime boxes ----------------------------------------------------------------------


def _boxes(buf: bytes, start: int = 0, end: int | None = None):
    """(type, payload start, payload end) for each box in buf[start:end]."""
    end = len(buf) if end is None else end
    pos, n = start, 0
    while pos + 8 <= end and n < MAX_BOXES:
        n += 1
        size, kind = struct.unpack(">I4s", buf[pos : pos + 8])
        head = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield kind, pos + head, pos + size
        pos += size


def _find_moov(f, file_size: int) -> bytes | None:
    """Walk the top-level boxes with seeks (mdat is skipped, never read) and return moov."""
    pos, n = 0, 0
    first = True
    while pos + 8 <= file_size and n < MAX_BOXES:
        n += 1
        f.seek(pos)
        hdr = f.read(16)
        if len(hdr) < 8:
            return None
        size, kind = struct.unpack(">I4s", hdr[:8])
        head = 8
        if size == 1 and len(hdr) >= 16:
            size, head = struct.unpack(">Q", hdr[8:16])[0], 16
        elif size == 0:
            size = file_size - pos
        if first and kind not in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"):
            return None  # not an ISO-BMFF / QuickTime file
        first = False
        if size < head:
            return None
        if kind == b"moov":
            if size - head > MAX_MOOV_BYTES:
                return None
            f.seek(pos + head)
            data = f.read(size - head)
            return data if len(data) == size - head else None
        pos += size
    return None


def _fixed(v: int) -> int:
    return v >> 16


def _when(secs: int) -> str | None:
    if secs <= 0:
        return None
    try:
        return (_EPOCH_1904 + timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OverflowError:
        return None


def _gps(s: str, m: VideoMeta) -> None:
    g = _ISO6709.match(s.strip())
    if g:
        lat, lon = float(g.group(1)), float(g.group(2))
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            m.gps_lat, m.gps_lon = lat, lon


def _apple_meta(buf: bytes, s: int, e: int, m: VideoMeta) -> None:
    """QuickTime `meta` (keys + ilst): creation date and location written by iPhones."""
    keys: list[str] = []
    for kind, ps, pe in _boxes(buf, s, e):
        if kind == b"keys" and pe - ps >= 8:
            count = struct.unpack(">I", buf[ps + 4 : ps + 8])[0]
            pos = ps + 8
            for _ in range(min(count, 1000)):
                if pos + 8 > pe:
                    break
                ksize = struct.unpack(">I", buf[pos : pos + 4])[0]
                if ksize < 8 or pos + ksize > pe:
                    break
                keys.append(buf[pos + 8 : pos + ksize].decode("utf-8", "replace"))
                pos += ksize
        elif kind == b"ilst":
            for item, ips, ipe in _boxes(buf, ps, pe):
                idx = struct.unpack(">I", item)[0]
                if not 1 <= idx <= len(keys):
                    continue
                for dk, dps, dpe in _boxes(buf, ips, ipe):
                    if dk != b"data" or dpe - dps < 8:
                        continue
                    val = buf[dps + 8 : dpe].decode("utf-8", "replace")
                    key = keys[idx - 1]
                    if key == "com.apple.quicktime.location.ISO6709":
                        _gps(val, m)
                    elif key == "com.apple.quicktime.creationdate" and re.match(r"^\d{4}-\d{2}-\d{2}T", val):
                        m.created_at = val[:32]


def _walk(buf: bytes, s: int, e: int, m: VideoMeta, depth: int = 0) -> None:
    if depth > 8:
        return
    for kind, ps, pe in _boxes(buf, s, e):
        if kind == b"mvhd" and pe - ps >= 20:
            ver = buf[ps]
            if ver == 1 and pe - ps >= 32:
                created, _mod, scale, dur = struct.unpack(">QQIQ", buf[ps + 4 : ps + 32])
            else:
                created, _mod, scale, dur = struct.unpack(">IIII", buf[ps + 4 : ps + 20])
            if scale:
                m.duration_s = round(dur / scale, 3)
            m.created_at = m.created_at or _when(created)
        elif kind == b"trak":
            sub = VideoMeta()
            _walk(buf, ps, pe, sub, depth + 1)
            if sub.has_video:
                m.has_video = True
                if sub.width and not m.width:
                    m.width, m.height = sub.width, sub.height
            m.has_audio = m.has_audio or sub.has_audio
        elif kind == b"tkhd" and pe - ps >= 84:
            off = ps + (88 if buf[ps] == 1 else 76)  # width, height (16.16) after the matrix
            if off + 8 <= pe:
                w, h = struct.unpack(">II", buf[off : off + 8])
                m.width, m.height = _fixed(w) or None, _fixed(h) or None
        elif kind == b"hdlr" and pe - ps >= 12:
            handler = buf[ps + 8 : ps + 12]
            m.has_video = m.has_video or handler == b"vide"
            m.has_audio = m.has_audio or handler == b"soun"
        elif kind == b"\xa9xyz" and pe - ps > 4:
            _gps(buf[ps + 4 : pe].decode("utf-8", "replace"), m)
        elif kind == b"meta":
            # ISO meta is a full box (4 bytes version/flags); QuickTime's is not: try both
            full = buf[ps : ps + 4] == b"\0\0\0\0" and buf[ps + 8 : ps + 12] in (b"hdlr", b"keys", b"ilst")
            _apple_meta(buf, ps + 4 if full else ps, pe, m)
        elif kind in _CONTAINERS:
            _walk(buf, ps, pe, m, depth + 1)


def read_meta(path: Path) -> VideoMeta | None:
    """None when the file is not an MP4/QuickTime container or its moov cannot be read."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            ftyp = f.read(12)
            moov = _find_moov(f, size)
    except OSError:
        return None
    if moov is None:
        return None
    m = VideoMeta()
    if ftyp[4:8] == b"ftyp":
        m.brand = ftyp[8:12].decode("ascii", "replace").strip()
    try:
        _walk(moov, 0, len(moov), m)
    except (struct.error, ValueError, IndexError):
        return m if m.duration_s is not None else None
    return m


# ---- the lane -----------------------------------------------------------------------------------


def extract_audio(src: Path, workdir: Path, duration_s: float, runner: tools.Runner) -> Path | None:
    dest = workdir / "audio.m4a"
    r = runner(
        [
            tools.AVCONVERT,
            "--preset",
            "PresetAppleM4A",
            "--source",
            str(src),
            "--output",
            str(dest),
            "--replace",
        ],
        120 + duration_s / 5,  # AAC export runs far faster than real time; this is a hard ceiling
    )
    ok = r.rc == 0 and dest.is_file() and not dest.is_symlink() and dest.stat().st_size > 0
    return dest if ok else None


def run(src: Path, workdir: Path, want_audio: bool, runner: tools.Runner = tools.run) -> VideoOut:
    meta = read_meta(src)
    params: dict = {"container": "mp4" if meta is not None else "unknown"}
    m = meta or VideoMeta()
    frame = office.quicklook(src, workdir, runner)
    params["keyframe"] = "qlmanage" if frame is not None else "none"
    audio = None
    if not want_audio:
        params["audio"] = "no consumer"
    elif meta is None or not m.has_audio:
        params["audio"] = "no audio track"
    elif m.duration_s is None or m.duration_s > MAX_AUDIO_S:
        params["audio"] = "too long or unknown length"
    else:
        audio = extract_audio(src, workdir, m.duration_s, runner)
        params["audio"] = "extracted" if audio is not None else "export failed"
    params.update(
        duration_s=m.duration_s, width=m.width, height=m.height, has_audio=m.has_audio, brand=m.brand
    )
    return VideoOut(meta=m, input=frame, audio=audio, params=params)
