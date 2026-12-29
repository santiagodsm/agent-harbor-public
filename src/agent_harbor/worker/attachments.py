"""Photo attachments of chat turns, worker side (task 0137, WP8; CHAT_EXPERIENCE_DESIGN 6.1).

The coordinator puts one marker line per photo in front of the task prompt (gateway/photo_chat.py):

    [[harbor-attachment:photo:<absolute path under .../staging/chat/>]]

Downscale (here, not in the coordinator: CLAUDE.md Rule 1): `/usr/bin/sips -Z 1568` to JPEG, at
most 1,568 px on the long side (the size the model reads without resizing). If sips fails, the
original copy is used when it is under the 5 MB API limit.

CLI path (`prepare`): the file is downscaled into `<conversation dir>/attachments/<name>` and the
marker becomes a plain instruction to read it with the Read tool. A marker whose file is not on this
machine (the turn ran on the MacBook; the staging dir is on the mini) or does not look like a staged
photo becomes a short note instead; nothing outside the staging dir is ever copied.

Fast path (`image_blocks`, for WP6): the same markers -> Anthropic image content blocks (base64
JPEG) plus the prompt without the markers.
"""

from __future__ import annotations

import base64
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger("agent_harbor.worker.attachments")

MARKER = re.compile(r"\[\[harbor-attachment:photo:([^\]\n]{1,1024})\]\]")
_STAGED = re.compile(r"/staging/chat/u[0-9]{1,20}/[A-Za-z0-9._-]{1,80}\.jpe?g$")
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # API limit per image
MAX_STAGED_BYTES = 20 * 1024 * 1024
MAX_SIDE_PX = 1568
SIPS = "/usr/bin/sips"
SIPS_TIMEOUT_S = 30.0
READ_TAIL = "before answering."


def _staged_file(raw: str) -> Path | None:
    """The marker's path if it is a regular file in a staging folder (no symlink), else None."""
    p = Path(raw.strip())
    if not p.is_absolute() or ".." in p.parts or not _STAGED.search(str(p)):
        return None
    try:
        if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_STAGED_BYTES:
            return None
    except OSError:
        return None
    return p


def downscale(src: Path, out: Path, run=subprocess.run) -> bool:
    """src -> out as a JPEG of at most MAX_SIDE_PX. False when neither sips nor a plain copy (under
    the API limit) worked."""
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        r = run(
            [SIPS, "-Z", str(MAX_SIDE_PX), "-s", "format", "jpeg", "-s", "formatOptions", "85"]
            + [str(src), "--out", str(out)],
            capture_output=True,
            text=True,
            timeout=SIPS_TIMEOUT_S,
            check=False,
        )
        if r.returncode == 0 and out.is_file() and 0 < out.stat().st_size <= MAX_IMAGE_BYTES:
            return True
        log.warning("photo downscale: sips exited %s: %s", r.returncode, (r.stderr or "").strip()[:200])
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("photo downscale: sips failed: %s", type(e).__name__)
    try:
        if src.stat().st_size > MAX_IMAGE_BYTES:
            return False
        shutil.copyfile(src, out)
    except OSError:
        return False
    return True


def has_markers(prompt: str | None) -> bool:
    return bool(prompt) and MARKER.search(prompt) is not None


def rewrite_prompt(prompt: str, cwd: Path) -> str:
    """Copy each staged photo into cwd/attachments and replace its marker with an instruction."""

    def one(m: re.Match) -> str:
        src = _staged_file(m.group(1))
        if src is None:
            return (
                "(Owner attached a photo, but it is not available on this machine. "
                "If you need it, say so in one line.)"
            )
        name = f"{src.parent.name}-{src.name}"
        if not downscale(src, cwd / "attachments" / name):
            return "(Owner attached a photo, but it could not be copied here.)"
        how = "(use the Read tool to see it)"
        return f"Owner attached a photo: Read ./attachments/{name} {how} {READ_TAIL}"

    return MARKER.sub(one, prompt)


def prepare(task: dict, cwd: Path) -> dict:
    """runner_claude: the task with its prompt rewritten for this conversation folder. Unchanged
    (same object) when the prompt has no marker."""
    prompt = task.get("prompt") or ""
    if not has_markers(prompt):
        return task
    return {**task, "prompt": rewrite_prompt(prompt, cwd)}


def image_blocks(prompt: str) -> tuple[list[dict], str]:
    """Fast path (WP6): ([image blocks], prompt without markers). A marker whose file is missing is
    replaced by the same short note as on the CLI path."""
    blocks: list[dict] = []

    def one(m: re.Match) -> str:
        src = _staged_file(m.group(1))
        if src is None:
            return "(Owner attached a photo, but it is not available.)"
        with tempfile.TemporaryDirectory(prefix="harbor-photo-") as tmp:
            out = Path(tmp) / "photo.jpg"
            try:
                data = out.read_bytes() if downscale(src, out) else None
            except OSError:
                data = None
        if data is None:
            return "(Owner attached a photo, but it could not be read.)"
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/jpeg",
                    "data": base64.b64encode(data).decode(),
                },
            }
        )
        return ""

    text = MARKER.sub(one, prompt or "").strip()
    return blocks, text
