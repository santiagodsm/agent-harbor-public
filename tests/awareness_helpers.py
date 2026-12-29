"""Shared test helpers for the awareness packages (task 0077 P1). Later packages reuse these."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

FAKE_HARBOR_MAC = Path(__file__).resolve().parent / "fixtures" / "fake_harbor_mac" / "harbor-mac"


def fake_harbor_mac(directory: Path, **data) -> Path:
    """Install the fake read-only helper in `directory` with its data (calendars, events, lists,
    reminders, fail, sleep). Returns the helper path; calls are logged to calls(directory)."""
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / "harbor-mac"
    shutil.copy2(FAKE_HARBOR_MAC, dest)
    dest.chmod(0o755)
    (directory / "fake-data.json").write_text(json.dumps(data))
    return dest


def calls(directory: Path) -> list[dict]:
    p = directory / "calls.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
