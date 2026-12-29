"""Running the local processors (pdftotext, sips, mdls; W19: textutil, qlmanage, avconvert): fixed
binaries, argv lists (never a shell), a hard timeout, internal-disk staging paths only (FP 3.5:
processors never touch HomeData, so they never become new TCC subjects). Tests swap `run` for a
fake that records every argv.

Each command runs in its own process group and the WHOLE group is killed on timeout (W19): a hung
`qlmanage` (seen on a malformed .xlsx) leaves helpers that keep the output pipe open, and a plain
`subprocess.run(timeout=...)` would then wait for them forever."""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# launchd and non-interactive shells on the mini have no Homebrew PATH: absolute paths, first hit
PDFTOTEXT_CANDIDATES = ("/opt/homebrew/bin/pdftotext", "/usr/local/bin/pdftotext")
SIPS = "/usr/bin/sips"
MDLS = "/usr/bin/mdls"
# W19 (spreadsheet, office, video lanes): stock macOS only, no Homebrew dependency
TEXTUTIL = "/usr/bin/textutil"
QLMANAGE = "/usr/bin/qlmanage"
AVCONVERT = "/usr/bin/avconvert"


@dataclass(frozen=True)
class CmdResult:
    rc: int
    out: str


Runner = Callable[[list[str], float], CmdResult]


def _kill_group(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            p.kill()
        except OSError:
            pass


def run(argv: list[str], timeout: float) -> CmdResult:
    try:
        p = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            start_new_session=True,  # own process group: a timeout kills helpers too
        )
    except OSError:
        return CmdResult(-2, "")
    try:
        out, _ = p.communicate(timeout=timeout)
        return CmdResult(p.returncode, out or "")
    except subprocess.TimeoutExpired:
        _kill_group(p)
        try:  # bounded: a helper that left the group must not hold us on the pipe
            p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            if p.stdout is not None:
                p.stdout.close()
        return CmdResult(-1, "")


def pdftotext_bin() -> str | None:
    for c in PDFTOTEXT_CANDIDATES:
        if Path(c).is_file():
            return c
    return None
