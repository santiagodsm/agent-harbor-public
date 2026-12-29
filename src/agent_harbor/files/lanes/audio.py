"""Audio lane, local and pure parts (W17; FP sections 6, 6.1, 6.2).

Everything here works on staging copies on the internal disk (FP 3.5: processors never touch
HomeData, so ffmpeg/ffprobe never become new TCC subjects). Processes are fixed binaries with argv
lists (never a shell) and a hard timeout. Tests swap `run` for a fake that records every argv.

  probe          ffprobe: duration, codec, container, tags (ID3/MP4/Vorbis), album art
  hint           speech or music from the cheap signals: caption, how it arrived, tags (6.1 1-3)
  sample_*       the sample check on the transcriber's output (6.1 step 4)
  transcode/cut  16 kHz mono WAV, then 20 s samples or ~10 min chunks
  plan_chunks    cut points at silences near every 10 minutes, 2 s overlap (FP 6 step 4)
  merge          chunk transcripts -> one `<stem>.transcript.json` + `<stem>.txt` (FP 6 step 6)

Thresholds are the design's starting values (FP 6.1: "tuned on the first 20 real files").
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.files.lanes.tools import CmdResult, Runner

PROCESSOR = "audio-lane"
VERSION = "1"
TRANSCRIPT_PROCESSOR = "transcribe-svc"

# launchd and non-interactive shells on the mini have no Homebrew PATH: absolute paths, first hit
FFMPEG_CANDIDATES = ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg")
FFPROBE_CANDIDATES = ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe")

PROBE_TIMEOUT_S = 60.0
TRANSCODE_TIMEOUT_S = 300.0
SILENCE_TIMEOUT_S = 300.0
CUT_TIMEOUT_S = 60.0

# chunking (FP 6 step 4)
TARGET_S = 600.0  # a chunk every 10 minutes
WINDOW_S = 60.0  # look for a silence this far either side of the target
OVERLAP_S = 2.0
SILENCE_NOISE = "-35dB"
SILENCE_MIN_S = 0.4

# sample check (FP 6.1 step 4)
SAMPLE_S = 20.0
SHORT_FILE_S = 90.0  # shorter files: one sample = the whole file (at most 60 s)
MUSIC_WPS = 0.7
MUSIC_NO_SPEECH = 0.5
SPEECH_WPS = 1.5
SPEECH_LOGPROB = -1.0

_CAPTION_MUSIC = re.compile(r"(?i)(?<![\w])(music|m[uú]sica|song|canci[oó]n)(?![\w])")
_CAPTION_SPEECH = re.compile(r"(?i)(?<![\w])(transcribe|transcribir|transcr[ií]belo|transcript)(?![\w])")
_RECORDER = re.compile(
    r"(?i)(media|voice ?memos?|voicememos|com\.apple\.voicememos|recording|grabaci[oó]n|nota de voz|"
    r"dictaphone|dictado)"
)
_MUSIC_MARKERS = re.compile(r"(?i)♪|[\[(]\s*(music|m[uú]sica|applause|aplausos|instrumental)\s*[\])]")
_WORD = re.compile(r"\w+", re.UNICODE)
_SILENCE_START = re.compile(r"silence_start:\s*(-?[0-9.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*(-?[0-9.]+)")
MUSIC_FORMATS = ("mp3", "flac", "mov,mp4,m4a,3gp,3g2,mj2", "ogg", "aiff", "wav")


def run(argv: list[str], timeout: float) -> CmdResult:
    """Like tools.run, but stderr is kept (ffmpeg reports silencedetect there)."""
    try:
        p = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        return CmdResult(p.returncode, p.stdout)
    except subprocess.TimeoutExpired:
        return CmdResult(-1, "")
    except OSError:
        return CmdResult(-2, "")


def _first(cands: Iterable[str]) -> str | None:
    for c in cands:
        if Path(c).is_file():
            return c
    return None


def ffmpeg_bin() -> str | None:
    return _first(FFMPEG_CANDIDATES)


def ffprobe_bin() -> str | None:
    return _first(FFPROBE_CANDIDATES)


class AudioToolError(RuntimeError):
    """ffmpeg/ffprobe missing, failed or timed out (the file falls back to catalog only)."""


# ---- probe ----------------------------------------------------------------------------------


@dataclass
class Probe:
    duration_s: float
    codec: str | None = None
    format_name: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    has_cover: bool = False

    def as_params(self) -> dict:
        return {
            "duration_s": round(self.duration_s, 2),
            "codec": self.codec,
            "format": self.format_name,
            "tags": {k: v for k, v in self.tags.items() if k in TAG_KEYS},
            "has_cover": self.has_cover,
        }


TAG_KEYS = ("title", "artist", "album_artist", "album", "genre", "date", "encoder", "comment")


def probe(src: Path, runner: Runner = run, ffprobe: str | None = None) -> Probe:
    exe = ffprobe or ffprobe_bin()
    if not exe:
        raise AudioToolError("ffprobe not found")
    res = runner(
        [exe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(src)], PROBE_TIMEOUT_S
    )
    if res.rc != 0:
        raise AudioToolError("not readable audio (ffprobe failed)")
    try:
        data = json.loads(res.out[res.out.find("{") :])
    except ValueError as e:
        raise AudioToolError("ffprobe gave no JSON") from e
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio:
        raise AudioToolError("no audio stream")
    try:
        duration = float(fmt.get("duration") or audio[0].get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if not math.isfinite(duration) or duration <= 0:
        raise AudioToolError("no duration")
    tags: dict[str, str] = {}
    # format tags (ID3/MP4) first, then stream tags (Ogg/Opus keep them on the stream)
    for src_tags in [fmt.get("tags") or {}] + [s.get("tags") or {} for s in audio]:
        for k, v in src_tags.items():
            key = str(k).lower()
            if key in TAG_KEYS and key not in tags and str(v).strip():
                tags[key] = str(v).strip()[:200]
    cover = any(
        s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") == 1
        for s in streams
    )
    return Probe(
        duration_s=duration,
        codec=str(audio[0].get("codec_name") or "")[:40] or None,
        format_name=str(fmt.get("format_name") or "")[:60] or None,
        tags=tags,
        has_cover=cover,
    )


# ---- speech or music: cheap signals (FP 6.1 steps 1-3) ---------------------------------------


def hint(
    captions: Iterable[str | None], intent: str, pr: Probe, original_name: str
) -> tuple[str | None, str]:
    """('speech'|'music'|None, how). None = not clear yet: run the sample check."""
    caps = [c for c in captions if c]
    music_cap = any(_CAPTION_MUSIC.search(c) for c in caps)
    speech_cap = any(_CAPTION_SPEECH.search(c) for c in caps)
    if music_cap != speech_cap:  # both words at once: not clear, keep looking
        return ("music" if music_cap else "speech"), "caption"
    if intent == "instruction":  # a Telegram voice note (FP 6.1 step 2, decision 10)
        return "speech", "arrival"
    t = pr.tags
    recorder_text = " ".join([t.get("title", ""), t.get("encoder", ""), t.get("comment", ""), original_name])
    if _RECORDER.search(recorder_text):
        return "speech", "tags"
    artist = t.get("artist") or t.get("album_artist")
    if artist and (t.get("album") or t.get("genre")):
        return "music", "tags"
    if artist and pr.has_cover and (pr.format_name or "") in MUSIC_FORMATS:
        return "music", "tags"
    return None, ""


# ---- sample check (FP 6.1 step 4) -------------------------------------------------------------


def sample_windows(duration: float) -> list[tuple[float, float]]:
    """(start, length) of the samples: three 20 s windows at 10%, 50%, 90%; a short file is one
    sample of itself (at most 60 s)."""
    if duration < SHORT_FILE_S:
        return [(0.0, round(min(duration, 60.0), 3))]
    out = []
    for f in (0.1, 0.5, 0.9):
        start = min(max(0.0, duration * f - SAMPLE_S / 2), max(0.0, duration - SAMPLE_S))
        out.append((round(start, 3), SAMPLE_S))
    return out


def _mean(vals: list[float]) -> float | None:
    vals = [v for v in vals if isinstance(v, (int, float)) and math.isfinite(v)]
    return sum(vals) / len(vals) if vals else None


def sample_verdict(transcript: dict, length: float) -> str | None:
    """'music' (non-speech), 'speech' or None (unclear) for one sample's transcript."""
    segs = [s for s in (transcript.get("segments") or []) if isinstance(s, dict)]
    text = " ".join(str(s.get("text") or "") for s in segs)
    if _MUSIC_MARKERS.search(text):
        return "music"
    words = len(_WORD.findall(_MUSIC_MARKERS.sub(" ", text)))
    wps = words / max(float(length), 1.0)
    nsp = _mean([s.get("no_speech_prob") for s in segs])
    lp = _mean([s.get("avg_logprob") for s in segs])
    if wps < MUSIC_WPS and (nsp is None or nsp > MUSIC_NO_SPEECH):
        return "music"  # no segments at all counts as non-speech
    if wps >= SPEECH_WPS and (lp is None or lp >= SPEECH_LOGPROB):
        return "speech"
    return None


def decide_samples(verdicts: list[str | None]) -> str | None:
    """2 of 3 (or 1 of 1) agree -> that kind; else None (ask the owner)."""
    if not verdicts:
        return None
    need = 2 if len(verdicts) >= 3 else len(verdicts)
    for kind in ("music", "speech"):
        if sum(1 for v in verdicts if v == kind) >= need:
            return kind
    return None


# ---- ffmpeg steps ------------------------------------------------------------------------------


def _ffmpeg(ffmpeg: str | None) -> str:
    exe = ffmpeg or ffmpeg_bin()
    if not exe:
        raise AudioToolError("ffmpeg not found")
    return exe


def transcode(src: Path, wav: Path, runner: Runner = run, ffmpeg: str | None = None) -> None:
    """16 kHz mono 16-bit WAV (FP 6 step 3)."""
    argv = [
        _ffmpeg(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav),
    ]  # fmt: skip
    res = runner(argv, TRANSCODE_TIMEOUT_S)
    if res.rc != 0 or not wav.is_file():
        wav.unlink(missing_ok=True)
        raise AudioToolError("ffmpeg could not decode the audio" + (" (timeout)" if res.rc == -1 else ""))


def cut(
    wav: Path, dest: Path, start: float, length: float, runner: Runner = run, ffmpeg: str | None = None
) -> None:
    argv = [
        _ffmpeg(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{start:.3f}", "-i", str(wav), "-t", f"{length:.3f}", "-c:a", "pcm_s16le", str(dest),
    ]  # fmt: skip
    res = runner(argv, CUT_TIMEOUT_S)
    if res.rc != 0 or not dest.is_file():
        dest.unlink(missing_ok=True)
        raise AudioToolError("ffmpeg could not cut the audio")


def silences(wav: Path, runner: Runner = run, ffmpeg: str | None = None) -> list[tuple[float, float]]:
    argv = [
        _ffmpeg(ffmpeg), "-nostdin", "-hide_banner", "-i", str(wav),
        "-af", f"silencedetect=noise={SILENCE_NOISE}:d={SILENCE_MIN_S}", "-f", "null", "-",
    ]  # fmt: skip
    res = runner(argv, SILENCE_TIMEOUT_S)
    if res.rc != 0:
        raise AudioToolError("ffmpeg silencedetect failed")
    return parse_silences(res.out)


def parse_silences(out: str) -> list[tuple[float, float]]:
    found, start = [], None
    for line in out.splitlines():
        m = _SILENCE_START.search(line)
        if m:
            start = max(0.0, float(m.group(1)))
            continue
        m = _SILENCE_END.search(line)
        if m and start is not None:
            found.append((start, float(m.group(1))))
            start = None
    return found


# ---- chunk plan and merge ----------------------------------------------------------------------


@dataclass(frozen=True)
class Chunk:
    index: int
    start: float  # where the chunk's audio starts (includes the overlap)
    end: float
    keep_from: float  # segments whose midpoint falls in [keep_from, keep_to) are kept
    keep_to: float | None  # None for the last chunk

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "start": self.start,
            "end": self.end,
            "keep_from": self.keep_from,
            "keep_to": self.keep_to,
        }

    @classmethod
    def from_dict(cls, d: dict) -> Chunk:
        return cls(int(d["index"]), float(d["start"]), float(d["end"]), float(d["keep_from"]),
                   None if d.get("keep_to") is None else float(d["keep_to"]))  # fmt: skip


def needs_split(duration: float) -> bool:
    return duration > TARGET_S + WINDOW_S


def plan_chunks(duration: float, found: list[tuple[float, float]]) -> list[Chunk]:
    """Cut near every 10 minutes at the silence closest to the target (within 60 s), else at the
    target itself; each chunk after the first starts 2 s early (overlap, deduped at merge)."""
    mids = sorted((a + b) / 2 for a, b in found if b > a)
    cuts: list[float] = []
    prev = 0.0
    while duration - prev > TARGET_S + WINDOW_S:
        target = prev + TARGET_S
        near = [m for m in mids if target - WINDOW_S <= m <= target + WINDOW_S and m > prev + OVERLAP_S]
        c = min(near, key=lambda m: abs(m - target)) if near else target
        cuts.append(round(c, 3))
        prev = c
    bounds = [0.0, *cuts, round(duration, 3)]
    out = []
    for i in range(len(bounds) - 1):
        last = i == len(bounds) - 2
        out.append(
            Chunk(
                index=i,
                start=round(max(0.0, bounds[i] - OVERLAP_S) if i else 0.0, 3),
                end=bounds[i + 1],
                keep_from=bounds[i],
                keep_to=None if last else bounds[i + 1],
            )
        )
    return out


def _shift(seg: dict, offset: float) -> dict:
    out = dict(seg)
    for k in ("start", "end"):
        if isinstance(out.get(k), (int, float)):
            out[k] = round(float(out[k]) + offset, 3)
    if isinstance(out.get("words"), list):
        words = []
        for w in out["words"]:
            if isinstance(w, dict):
                w = dict(w)
                for k in ("start", "end"):
                    if isinstance(w.get(k), (int, float)):
                        w[k] = round(float(w[k]) + offset, 3)
                words.append(w)
        out["words"] = words
    return out


def merge(parts: list[tuple[Chunk, dict]], file_id: int, duration: float) -> tuple[dict, str]:
    """Chunk transcripts (transcribe-svc `<stem>.transcript.json`) -> one transcript + plain text.
    Segment times become absolute; overlap duplicates are dropped by segment midpoint."""
    segments: list[dict] = []
    chunks: list[dict] = []
    lang_time: dict[str, float] = {}
    model = None
    for ch, tr in sorted(parts, key=lambda x: x[0].index):
        lang = tr.get("language") if isinstance(tr.get("language"), str) else None
        model = model or tr.get("model")
        chunks.append({**ch.as_dict(), "language": lang, "job_id": tr.get("job_id")})
        if lang:
            lang_time[lang] = lang_time.get(lang, 0.0) + (ch.end - ch.start)
        for s in tr.get("segments") or []:
            if not isinstance(s, dict) or not str(s.get("text") or "").strip():
                continue
            s2 = _shift(s, ch.start)
            st, en = s2.get("start"), s2.get("end")
            mid = (
                (float(st) + float(en)) / 2
                if isinstance(st, (int, float)) and isinstance(en, (int, float))
                else None
            )
            if mid is not None:
                if ch.index and mid < ch.keep_from:
                    continue  # already in the previous chunk (overlap)
                if ch.keep_to is not None and mid >= ch.keep_to:
                    continue
            s2["chunk"] = ch.index
            if lang:
                s2["language"] = lang
            segments.append(s2)
    main = max(lang_time, key=lambda k: lang_time[k]) if lang_time else None
    text = "\n".join(str(s["text"]).strip() for s in segments).strip()
    transcript = {
        "version": 1,
        "processor": PROCESSOR,
        "processor_version": VERSION,
        "file_id": int(file_id),
        "duration_s": round(float(duration), 2),
        "language": main,
        "languages": sorted(lang_time),
        "model": model,
        "chunks": chunks,
        "segments": segments,
    }
    return transcript, (text + "\n" if text else "")
