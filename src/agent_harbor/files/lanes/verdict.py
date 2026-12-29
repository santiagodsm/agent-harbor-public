"""The file_enrich verdict: JSON schema (given to Claude with --json-schema) and validation.

Pure, standard library only; used by the mini worker (schema + an early check) and by harbor-files
(the check that counts: model output is untrusted, it is validated again on arrival). Fields follow
FP section 5: kind, title, doc_date, category, subfolder, tags, people, orgs, amounts, dates,
summary, text (when Claude transcribed), sensitive (+ reason), confidence, reasons.

Nothing in a verdict is ever used as a path: category must match the category grammar (and the
exit step checks it exists in the catalog), subfolder is re-slugged and checked against FP
decision 3, the destination is built by code (paths.destination). Free text is length-limited and
ID-masked (policy.mask_ids) before anything stores it. Empty strings stand for "unknown" (the
schema avoids nulls so it stays within what --json-schema is known to accept).
"""

from __future__ import annotations

import math
import re
from datetime import date

from agent_harbor.files.lanes.policy import mask_ids

KINDS = ("document", "photo", "screenshot", "other")
MAX_LIST = 20
MAX_TITLE = 200
MAX_SUMMARY = 1500
MAX_TEXT = 50_000
MAX_ITEM = 120
_CATEGORY_RE = re.compile(r"^[a-z][a-z-]{1,30}$")
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class VerdictError(ValueError):
    """The verdict is malformed: the file falls back to the catalog-only proposal."""


def schema(categories: list[str]) -> dict:
    """JSON schema for --json-schema. `categories` = the catalog's top-level paths."""
    s_list = {"type": "array", "maxItems": MAX_LIST, "items": {"type": "string", "maxLength": MAX_ITEM}}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "kind",
            "title",
            "doc_date",
            "category",
            "subfolder",
            "tags",
            "people",
            "orgs",
            "amounts",
            "dates",
            "summary",
            "text",
            "sensitive",
            "sensitive_reason",
            "confidence",
            "reasons",
        ],
        "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "title": {"type": "string", "maxLength": MAX_TITLE},
            "doc_date": {"type": "string", "pattern": r"^(\d{4}-\d{2}-\d{2})?$"},
            "category": {"type": "string", "enum": sorted(categories)},
            "subfolder": {"type": "string", "maxLength": 60, "pattern": r"^([a-z0-9]+(-[a-z0-9]+)*)?$"},
            "tags": s_list,
            "people": s_list,
            "orgs": s_list,
            "amounts": {
                "type": "array",
                "maxItems": MAX_LIST,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["value", "currency"],
                    "properties": {
                        "value": {"type": "number"},
                        "currency": {"type": "string", "pattern": r"^([A-Z]{3})?$"},
                    },
                },
            },
            "dates": {
                "type": "array",
                "maxItems": MAX_LIST,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["date", "what"],
                    "properties": {
                        "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                        "what": {"type": "string", "maxLength": MAX_ITEM},
                    },
                },
            },
            "summary": {"type": "string", "maxLength": MAX_SUMMARY},
            "text": {"type": "string", "maxLength": MAX_TEXT},
            "sensitive": {"type": "boolean"},
            "sensitive_reason": {"type": "string", "maxLength": 200},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "reasons": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 200}},
        },
    }


def _text(v, field: str, limit: int, required: bool = False) -> str | None:
    if v is None or v == "":
        if required:
            raise VerdictError(f"{field} missing")
        return None
    if not isinstance(v, str):
        raise VerdictError(f"{field} must be text")
    v = " ".join(v.split()) if limit <= MAX_SUMMARY else v.strip()
    return mask_ids(v[:limit]) or None


def _date(v) -> str | None:
    if not isinstance(v, str) or not _DATE_RE.match(v):
        return None
    try:
        date.fromisoformat(v)
    except ValueError:
        return None
    return v


def _slug(s: str, n: int) -> str:
    import unicodedata

    t = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:n].rstrip("-")


def _str_list(v, field: str) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list):
        raise VerdictError(f"{field} must be a list")
    out: list[str] = []
    for x in v[:MAX_LIST]:
        if isinstance(x, str) and x.strip():
            t = mask_ids(" ".join(x.split())[:MAX_ITEM])
            if t and t not in out:
                out.append(t)
    return out


def validate(raw, categories: list[str] | None = None) -> dict:
    """Normalize a verdict. Raises VerdictError when it cannot be used at all.
    `categories`: when given, a category outside it is still returned (the exit step turns an
    unknown one into `needs_category_approval`), but it must follow the category grammar."""
    if not isinstance(raw, dict):
        raise VerdictError("verdict must be an object")
    kind = raw.get("kind")
    if kind not in KINDS:
        kind = "other"
    cat = raw.get("category")
    if not isinstance(cat, str) or not _CATEGORY_RE.match(cat):
        raise VerdictError("category must be a lowercase word")
    conf = raw.get("confidence")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(conf):
        raise VerdictError("confidence must be a number")
    conf = min(1.0, max(0.0, float(conf)))
    if categories is not None and cat not in categories:
        conf = min(conf, 0.5)  # an unknown category is never a confident answer
    sensitive = raw.get("sensitive")
    if not isinstance(sensitive, bool):
        raise VerdictError("sensitive must be true or false")
    sub = raw.get("subfolder")
    subfolder = None
    if isinstance(sub, str) and sub.strip():
        s = sub if _SLUG_RE.match(sub) and len(sub) <= 60 else _slug(sub, 60)
        subfolder = s or None
    tags = sorted({_slug(t, 40) for t in _str_list(raw.get("tags"), "tags")} - {""})
    amounts = []
    for a in (raw.get("amounts") or [])[:MAX_LIST] if isinstance(raw.get("amounts"), list) else []:
        if not isinstance(a, dict):
            continue
        val = a.get("value")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            continue
        cur = a.get("currency") if isinstance(a.get("currency"), str) else ""
        amounts.append({"value": float(val), "currency": cur if _CURRENCY_RE.match(cur) else ""})
    dates = []
    for d in (raw.get("dates") or [])[:MAX_LIST] if isinstance(raw.get("dates"), list) else []:
        if isinstance(d, dict) and _date(d.get("date")):
            what = d.get("what") if isinstance(d.get("what"), str) else ""
            dates.append({"date": d["date"], "what": mask_ids(" ".join(what.split())[:MAX_ITEM]) or ""})
    reasons = _str_list(raw.get("reasons"), "reasons")[:5]
    return {
        "kind": kind,
        "title": _text(raw.get("title"), "title", MAX_TITLE),
        "doc_date": _date(raw.get("doc_date")),
        "category": cat,
        "subfolder": subfolder,
        "tags": tags,
        "people": _str_list(raw.get("people"), "people"),
        "orgs": _str_list(raw.get("orgs"), "orgs"),
        "amounts": amounts,
        "dates": dates,
        "summary": _text(raw.get("summary"), "summary", MAX_SUMMARY),
        "text": _text(raw.get("text"), "text", MAX_TEXT),
        "sensitive": sensitive,
        "sensitive_reason": _text(raw.get("sensitive_reason"), "sensitive_reason", 200),
        "confidence": conf,
        "reasons": reasons,
    }
