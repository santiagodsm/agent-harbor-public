"""ffprobe / ffmpeg on staging copies (internal disk) only, always with a timeout.

The decoded audio is raw little-endian float32, 16 kHz mono (what Whisper expects), written next
to the staging copy. The MLX child reads that file with numpy, so mlx-whisper never starts its
own ffmpeg (which would have no timeout).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

SAMPLE_RATE = 16000
# launchd and non-interactive shells on the mini lack /opt/homebrew/bin (CLAUDE.md conventions)
SEARCH_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


class AudioError(RuntimeError):
    """The file is not decodable audio, too long, or ffmpeg failed or timed out."""


def find_tool(name: str) -> str | None:
    return shutil.which(name, path=os.environ.get("PATH", "") + ":" + SEARCH_PATH)


def probe_duration(path: Path, timeout: float) -> float:
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        raise AudioError("ffprobe not found")
    try:
        p = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise AudioError(f"ffprobe did not finish within {timeout:g} s") from e
    if p.returncode != 0:
        raise AudioError(f"not readable audio ({p.stderr.strip()[:200]})")
    try:
        return float(json.loads(p.stdout)["format"]["duration"])
    except (ValueError, KeyError, TypeError) as e:
        raise AudioError("ffprobe reported no duration") from e


def decode_f32(src: Path, dest: Path, timeout: float) -> float:
    """Decode to 16 kHz mono float32 raw; returns the decoded length in seconds."""
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        raise AudioError("ffmpeg not found")
    cmd = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "f32le",
        str(dest),
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        dest.unlink(missing_ok=True)
        raise AudioError(f"ffmpeg did not finish within {timeout:g} s") from e
    if p.returncode != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise AudioError(f"ffmpeg could not decode the audio ({p.stderr.strip()[:200]})")
    return dest.stat().st_size / 4 / SAMPLE_RATE
