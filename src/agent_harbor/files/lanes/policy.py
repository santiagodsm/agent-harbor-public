"""Policy of the file_enrich step (W9; FP decision 5, Q11, PA 5.1). Pure, standard library only:
imported by harbor-files AND by the mini worker, so both apply the same rules.

- Trusted source: a file the owner uploaded himself to the personal bot (hand-off source channel
  `telegram` and sender id = the authorized Telegram user). Everything else (mail attachments,
  web downloads, other senders, unknown) is untrusted. Decided by code from the hand-off, never
  from model text. Fail closed: missing fields mean untrusted.
- Caption word `private`/`privado`/`privada` on any arrival: the file never reaches Claude
  (catalog only; marked sensitive so W18 encrypts it).
- Q11 switch (ONE switch, read by both processes): untrusted files are enriched only when the
  marker file `<home>/config/file-enrich-untrusted-verified` exists and holds exactly the pinned
  Claude Code version on which the live test (tests/test_file_enrich_worker.py, `live`) passed.
  Missing, unreadable or another version: untrusted files are cataloged without enrichment.
  A Claude Code update therefore closes the switch by itself until the test is run again.
- ID-like numbers are masked in everything the pipeline stores (FP decision 5): long digit runs
  (cards, accounts, SSN, CLABE, phone) and uppercase letter+digit codes (passport, CURP, RFC).
  The last 4 characters stay, so `/find 1234` still works.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from agent_harbor.config import AUTHORIZED_USER_ID

TRUSTED_CHANNELS = ("telegram",)
OWNER_SENDERS = (str(AUTHORIZED_USER_ID),)
SWITCH_NAME = "file-enrich-untrusted-verified"

_PRIVATE_RE = re.compile(r"(?i)(?<![\w])(private|privado|privada)(?![\w])")


def is_trusted(channel: str | None, sender_id: str | None, owners: Iterable[str] = OWNER_SENDERS) -> bool:
    if not channel or not sender_id:
        return False
    return str(channel).strip().lower() in TRUSTED_CHANNELS and str(sender_id).strip() in set(owners)


def is_private(captions: Iterable[str | None]) -> bool:
    return any(bool(c) and bool(_PRIVATE_RE.search(str(c))) for c in captions)


def switch_path(home: Path) -> Path:
    return Path(home) / "config" / SWITCH_NAME


def untrusted_enrich_open(home: Path, pinned_version: str) -> bool:
    """True only when the marker names exactly the pinned Claude Code version (fail closed)."""
    p = switch_path(home)
    try:
        if p.is_symlink() or not p.is_file() or p.stat().st_size > 200:
            return False
        return p.read_text(encoding="utf-8").strip() == str(pinned_version).strip() != ""
    except OSError:
        return False


# ---- ID masking ---------------------------------------------------------------------------------

# digit runs: contiguous, or groups joined by ONE kind of separator (all dashes or all spaces), so a
# date (2026-10-27) next to a time or a number is never glued into one long "ID"
_DIGITS_RE = re.compile(
    r"(?<![\w*])\d+(?:-\d+)+(?![\w])|(?<![\w*])\d+(?: \d+)+(?![\w])|(?<![\w*])\d+(?![\w])"
)
# uppercase codes with letters and at least 5 digits (passport A12345678, CURP, RFC, IBAN parts)
_CODE_RE = re.compile(r"(?<![\w*])[A-Z0-9]{8,24}(?![\w])")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
MIN_ID_DIGITS = 9


def _mask(s: str) -> str:
    alnum = re.sub(r"[^A-Za-z0-9]", "", s)
    return "***" + alnum[-4:]


def _digits(m: re.Match) -> str:
    s = m.group(0)
    n = sum(ch.isdigit() for ch in s)
    if n < MIN_ID_DIGITS or _DATE_RE.search(s):
        return s
    return _mask(s)


def _code(m: re.Match) -> str:
    s = m.group(0)
    digits = sum(ch.isdigit() for ch in s)
    letters = sum(ch.isalpha() for ch in s)
    if digits >= 5 and letters >= 1:
        return _mask(s)
    return s


def mask_ids(text: str | None) -> str | None:
    if text is None:
        return None
    out = _DIGITS_RE.sub(_digits, str(text))
    return _CODE_RE.sub(_code, out)
