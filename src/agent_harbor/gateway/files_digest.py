"""W18's filing part of the engine digest, formatted from harbor-files' GET /v1/digest answer.

Pure (no I/O, no imports of harbor-files internals): the coordinator (gateway/matters_topic.py)
calls it. Moved out of files/autofile.py at the wave B integration so the coordinator side never
imports modules that start processes (tests/test_phase1_rule1.py)."""

from __future__ import annotations


def digest_lines(d: dict) -> list[tuple[str, list[str]]]:
    """The digest sections for the engine digest text (pure: the gateway calls it on the API answer)."""
    out: list[tuple[str, list[str]]] = []
    auto = d.get("auto_filed") or []
    if auto:
        lines = [f"- {a.get('title') or 'file'} -> {a.get('where') or '?'}" for a in auto]
        extra = int(d.get("auto_filed_total") or len(auto)) - len(auto)
        if extra > 0:
            lines.append(f"- and {extra} more (/files)")
        out.append(("Filed automatically", lines))
    notes = []
    if int(d.get("held") or 0):
        notes.append(
            f"- {int(d['held'])} sensitive file(s) kept in the inbox: the encryption key is not set up yet"
        )
    if int(d.get("pending_over_3_days") or 0):
        notes.append(f"- {int(d['pending_over_3_days'])} file(s) waiting for you over 3 days (/inbox)")
    if notes:
        out.append(("Files", notes))
    return out
