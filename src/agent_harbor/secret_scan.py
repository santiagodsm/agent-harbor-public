"""Scan files for token-like secrets so they never reach a commit or a backup.

Usage: python -m agent_harbor.secret_scan <path> [<path> ...]
Exit 1 if anything matches. Binary files and common build/VCS directories are skipped.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PATTERNS: dict[str, re.Pattern[str]] = {
    "telegram-bot-token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "github-token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    "github-fine-grained-token": re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}\b"),
    "private-key-block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "anthropic-key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
}

SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "build"}
SKIP_SUFFIXES = {".dmg", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".png", ".jpg", ".pdf", ".zip", ".gz"}


def iter_files(paths: list[Path]):
    for root in paths:
        if root.is_file():
            yield root
            continue
        for p in root.rglob("*"):
            if any(part in SKIP_DIRS for part in p.parts):
                continue
            if p.is_file() and p.suffix not in SKIP_SUFFIXES:
                yield p


def scan_text(text: str) -> list[str]:
    """Return the names of patterns found in `text`."""
    return [name for name, rx in PATTERNS.items() if rx.search(text)]


def scan(paths: list[Path]) -> list[tuple[Path, str]]:
    findings: list[tuple[Path, str]] = []
    for f in iter_files(paths):
        try:
            data = f.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:4096]:
            continue  # binary
        text = data.decode("utf-8", errors="replace")
        for name in scan_text(text):
            findings.append((f, name))
    return findings


def main(argv: list[str]) -> int:
    paths = [Path(a) for a in argv[1:]] or [Path(".")]
    findings = scan(paths)
    for f, name in findings:
        # Report the location and kind only; never echo the matched value.
        print(f"SECRET? {name} in {f}")
    if findings:
        print(f"{len(findings)} possible secret(s) found", file=sys.stderr)
        return 1
    print("no secrets found")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
