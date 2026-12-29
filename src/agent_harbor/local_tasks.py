"""Bounded capability classes (ARCHITECTURE.md §4.4, Phase 5): prompts and objective validators.

Pure code (no I/O, no processes), shared by the worker's local runner, the escalated cloud run and
the benchmark harness (scripts/bench/local-models.py), so a benchmark score measures exactly the
prompt and validator the runtime uses.

Three classes are defined. Each validator checks format and grounding in the source only; it
never trusts the model's own claims:

- ``log_summary``: JSON {summary, status, errors[{line, what}]}; every ``errors[].line`` must be
  a verbatim excerpt of the log, and a log with error-looking lines must report at least one.
- ``extract_json``: JSON object with exactly the requested fields (string or null); every
  non-null value must appear in the source text.
- ``classify``: JSON {label}; the label must be one of the allowed labels.

Every other kind of work (chat, plan, dev, review, anything that writes) is not a bounded class
and is never routed to a local model (see agent_harbor.coordinator.router).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

CLASSES = ("log_summary", "extract_json", "classify")
# Bumped whenever a prompt or validator changes: benchmark numbers are only valid for one version.
PROMPT_VERSION = 2
ALIASES = {
    "summarize": "log_summary",
    "summarise": "log_summary",
    "summary": "log_summary",
    "log_summary": "log_summary",
    "extract": "extract_json",
    "extract_json": "extract_json",
    "classify": "classify",
}
STATUSES = ("healthy", "degraded", "failing")
MAX_INPUT_CHARS = 24_000
ERROR_LINE_RE = re.compile(r"\b(ERROR|FATAL|CRITICAL|Traceback|panic:|Exception)\b")

SYSTEM = (
    "You are a careful assistant that answers with ONE JSON object only: no prose, no markdown, "
    "no code fences. Use only facts present in the input."
)


class PayloadError(ValueError):
    pass


@dataclass
class Validation:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    value: dict | None = None

    def as_dict(self) -> dict:
        return {"ok": self.ok, "reasons": self.reasons[:10]}


def canonical_class(name: str) -> str | None:
    return ALIASES.get((name or "").strip().lower())


# ---- payloads ------------------------------------------------------------------------------


def _names(spec: str) -> list[str]:
    out = []
    for raw in spec.split(","):
        n = raw.strip()
        if n and n not in out:
            out.append(n)
    return out


def parse_command(cls: str, text: str) -> dict:
    """Payload from a Telegram `/local <class> ...` command body.

    log_summary: the log text. extract_json: ``field1,field2 :: text``. classify:
    ``label1,label2 :: text``."""
    text = (text or "").strip()
    if not text:
        raise PayloadError("no input")
    if len(text) > MAX_INPUT_CHARS:
        raise PayloadError(f"input longer than {MAX_INPUT_CHARS} characters")
    if cls == "log_summary":
        return {"log": text}
    spec, sep, body = text.partition("::")
    if not sep or not body.strip():
        raise PayloadError("use: <names, comma separated> :: <text>")
    names = _names(spec)
    if not 1 <= len(names) <= 20 or any(not re.fullmatch(r"[A-Za-z0-9_ -]{1,40}", n) for n in names):
        raise PayloadError("1 to 20 names of letters, digits, spaces, '-' or '_'")
    if cls == "extract_json":
        return {"text": body.strip(), "fields": {n: "" for n in names}}
    if cls == "classify":
        if len(names) < 2:
            raise PayloadError("classify needs at least two labels")
        return {"text": body.strip(), "labels": names}
    raise PayloadError(f"unknown class {cls}")


def check_payload(cls: str, payload: dict) -> None:
    if cls not in CLASSES or not isinstance(payload, dict):
        raise PayloadError("unknown class or payload")
    src = source_text(cls, payload)
    if not isinstance(src, str) or not src.strip() or len(src) > MAX_INPUT_CHARS:
        raise PayloadError("source text missing or too long")
    if cls == "extract_json" and not (isinstance(payload.get("fields"), dict) and payload["fields"]):
        raise PayloadError("extract_json needs fields")
    if cls == "classify":
        labels = payload.get("labels")
        if not (isinstance(labels, list) and len(labels) >= 2 and all(isinstance(x, str) for x in labels)):
            raise PayloadError("classify needs at least two labels")


def source_text(cls: str, payload: dict) -> str:
    return payload.get("log") if cls == "log_summary" else payload.get("text")


# ---- prompts -------------------------------------------------------------------------------


def schema(cls: str, payload: dict) -> dict:
    """JSON schema of the expected answer (also passed to Claude's --json-schema on escalation)."""
    if cls == "log_summary":
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["summary", "status", "errors"],
            "properties": {
                "summary": {"type": "string", "maxLength": 800},
                "status": {"type": "string", "enum": list(STATUSES)},
                "errors": {
                    "type": "array",
                    "maxItems": 20,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["line", "what"],
                        "properties": {"line": {"type": "string"}, "what": {"type": "string"}},
                    },
                },
            },
        }
    if cls == "extract_json":
        names = list(payload["fields"])
        return {
            "type": "object",
            "additionalProperties": False,
            "required": names,
            "properties": {n: {"type": ["string", "null"]} for n in names},
        }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["label"],
        "properties": {"label": {"type": "string", "enum": list(payload["labels"])}},
    }


def instructions(cls: str, payload: dict) -> str:
    if cls == "log_summary":
        return (
            "Summarise the log below for an operator.\n"
            'Answer with JSON: {"summary": "<at most 3 sentences>", "status": "healthy" | "degraded" | '
            '"failing", "errors": [{"line": "<an error line copied EXACTLY from the log>", "what": '
            '"<what it means, a few words>"}]}.\n'
            "Status: healthy = nothing failed (only routine or expected events); degraded = something "
            "failed but it recovered, or one part fails while the rest keeps working; failing = the "
            "job or service did not do its work and has not recovered.\n"
            "Rules: copy each error line character for character (you may drop the timestamp prefix "
            "but nothing else); list every distinct error or failure (at most 20); errors is [] only "
            "if nothing failed; in the summary name the components involved and the specific "
            "identifiers that appear in the log (task or job numbers, file names, model names, "
            "paths, hosts).\n\nLOG:\n" + payload["log"]
        )
    if cls == "extract_json":
        fields = payload["fields"]
        desc = "\n".join(f"- {n}" + (f": {d}" if d else "") for n, d in fields.items())
        keys = ", ".join(f'"{n}": ...' for n in fields)
        return (
            "Extract these fields from the text below:\n" + desc + "\n"
            "Answer with JSON with exactly these keys: {" + keys + "}.\n"
            "Each value is copied exactly as written in the text (same spelling, digits and "
            "punctuation), or null when the text does not state it. Never compute, convert or "
            "guess.\n\nTEXT:\n" + payload["text"]
        )
    labels = payload["labels"]
    guide = payload.get("label_guide") or {}
    lines = "\n".join(f"- {lb}" + (f": {guide[lb]}" if guide.get(lb) else "") for lb in labels)
    return (
        "Classify the text below into exactly one of these labels:\n" + lines + "\n"
        'Answer with JSON: {"label": "<one label, exactly as written above>"}.\n\nTEXT:\n' + payload["text"]
    )


def messages(cls: str, payload: dict) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": instructions(cls, payload)},
    ]


# ---- validation ----------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S)
_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def parse_json_answer(text: str | dict | None) -> tuple[dict | None, str | None]:
    if isinstance(text, dict):
        return text, None
    if not isinstance(text, str) or not text.strip():
        return None, "empty answer"
    t = _THINK_RE.sub("", text).strip()
    m = _FENCE_RE.match(t)
    if m:
        t = m.group(1).strip()
    try:
        v = json.loads(t)
    except ValueError:
        return None, "answer is not valid JSON"
    if not isinstance(v, dict):
        return None, "answer is not a JSON object"
    return v, None


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().casefold()


def grounded(excerpt: str, source: str) -> bool:
    e = norm(excerpt)
    return bool(e) and e in norm(source)


def validate(cls: str, payload: dict, answer: str | dict | None) -> Validation:
    v, err = parse_json_answer(answer)
    if v is None:
        return Validation(False, [err or "unparseable"])
    reasons: list[str] = []
    src = source_text(cls, payload) or ""
    if cls == "log_summary":
        if set(v) != {"summary", "status", "errors"}:
            reasons.append("keys must be exactly summary, status, errors")
        summary, status, errors = v.get("summary"), v.get("status"), v.get("errors")
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 800:
            reasons.append("summary must be a non-empty string of at most 800 characters")
        if status not in STATUSES:
            reasons.append("status must be healthy, degraded or failing")
        if not isinstance(errors, list) or len(errors) > 20:
            reasons.append("errors must be a list of at most 20 items")
            errors = []
        for i, e in enumerate(errors):
            if (
                not isinstance(e, dict)
                or not isinstance(e.get("line"), str)
                or not isinstance(e.get("what"), str)
            ):
                reasons.append(f"errors[{i}] must have string line and what")
                continue
            if not grounded(e["line"], src):
                reasons.append(f"errors[{i}].line is not an excerpt of the log")
        if ERROR_LINE_RE.search(src) and isinstance(errors, list) and not errors:
            reasons.append("the log has error lines but none were reported")
    elif cls == "extract_json":
        names = set(payload["fields"])
        if set(v) != names:
            reasons.append("keys must be exactly: " + ", ".join(sorted(names)))
        for n in sorted(names & set(v)):
            val = v[n]
            if val is None:
                continue
            if not isinstance(val, str):
                reasons.append(f"{n} must be a string or null")
            elif not grounded(val, src):
                reasons.append(f"{n} value is not in the source text")
    elif cls == "classify":
        if set(v) != {"label"}:
            reasons.append("keys must be exactly: label")
        if v.get("label") not in payload["labels"]:
            reasons.append("label is not one of the allowed labels")
    else:
        reasons.append(f"unknown class {cls}")
    return Validation(not reasons, reasons, v)


def render(cls: str, value: dict) -> str:
    """Human-readable Telegram text of a validated answer."""
    if cls == "log_summary":
        lines = [f"{value['summary']} (status: {value['status']})"]
        for e in value.get("errors") or []:
            lines.append(f"- {e['what']}: {e['line']}")
        return "\n".join(lines)
    return json.dumps(value, ensure_ascii=False, indent=1)
