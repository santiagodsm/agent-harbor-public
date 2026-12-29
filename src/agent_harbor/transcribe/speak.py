"""Text to a Telegram voice note with macOS `say` (task 0137, WP8; CHAT_EXPERIENCE_DESIGN 6.3).

Lives in transcribe-svc, not in the coordinator: CLAUDE.md Rule 1 (the coordinator process never
starts a process; tests/test_phase1_rule1.py) and transcribe-svc is already the local media service
(ffmpeg, timeouts, internal-disk staging). Route: `POST /v1/speak` (api.py), token like the others.

`say -v Paulina` (es_MX) or `say -v Samantha` (en_US) -> AIFF -> ffmpeg -> OGG/Opus 48 kHz mono
32 kb/s (what Telegram's sendVoice shows as a voice note). Files in
`<home>/tmp/speak/<random>/` (internal disk), always removed. One synthesis at a time (a lock), each
step with a hard timeout. `say -o` writes a file and never touches the audio device: no TCC.
Near-zero memory: two short child processes of a few MB.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
import threading
from pathlib import Path

from agent_harbor.transcribe.audio import find_tool

SAY_BIN = "/usr/bin/say"
VOICES = {"es": "Paulina", "en": "Samantha"}  # both built into macOS (checked on the mini 2026-11-15)
TEXT_MAX = 1000
SAY_TIMEOUT_S = 30.0
FFMPEG_TIMEOUT_S = 30.0
_ONE_AT_A_TIME = threading.Lock()


class VoiceError(RuntimeError):
    pass


def synthesize(text: str, lang: str, out_dir: Path, run=subprocess.run, ffmpeg: str | None = None) -> Path:
    """text -> <out_dir>/reply.ogg (OGG/Opus). Raises VoiceError. `run` is injectable for tests."""
    voice = VOICES.get(lang, VOICES["es"])
    ff = ffmpeg or find_tool("ffmpeg")
    if ff is None:
        raise VoiceError("ffmpeg not found")
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    src = out_dir / "speech.txt"
    aiff = out_dir / "reply.aiff"
    ogg = out_dir / "reply.ogg"
    src.write_text(text, encoding="utf-8")  # -f file: the text is never on a command line
    try:
        r = run(
            [SAY_BIN, "-v", voice, "-o", str(aiff), "-f", str(src)],
            capture_output=True,
            text=True,
            timeout=SAY_TIMEOUT_S,
            check=False,
        )
        if r.returncode != 0 or not aiff.is_file():
            raise VoiceError(f"say exited {r.returncode}: {(r.stderr or '').strip()[:200]}")
        r = run(
            [ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(aiff), "-ac", "1", "-ar", "48000"]
            + ["-c:a", "libopus", "-b:a", "32k", "-application", "voip", str(ogg)],
            capture_output=True,
            text=True,
            timeout=FFMPEG_TIMEOUT_S,
            check=False,
        )
        if r.returncode != 0 or not ogg.is_file() or ogg.stat().st_size == 0:
            raise VoiceError(f"ffmpeg exited {r.returncode}: {(r.stderr or '').strip()[:200]}")
    except subprocess.TimeoutExpired as e:
        raise VoiceError(f"{Path(str(e.cmd[0])).name} timed out") from e
    except OSError as e:
        raise VoiceError(f"{type(e).__name__}: {e}") from e
    return ogg


def speak(home: Path, text: str, lang: str, synth=None) -> bytes:
    """The OGG/Opus bytes of `text`; the temp folder is removed whatever happens."""
    text = (text or "").strip()
    if not text:
        raise VoiceError("nothing to say")
    if len(text) > TEXT_MAX:
        raise VoiceError(f"text over {TEXT_MAX} characters")
    d = Path(home) / "tmp" / "speak" / secrets.token_hex(8)
    with _ONE_AT_A_TIME:
        try:
            return (synth or synthesize)(text, lang, d).read_bytes()
        finally:
            shutil.rmtree(d, ignore_errors=True)
