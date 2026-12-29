"""What a failed `claude -p` run actually said (task 0127, fix 1), and whether it is a login problem
(fix 2). Plain code, standard library only: the worker, the coordinator and the MCP servers import it.

`claude -p --output-format json` can exit 0 with `is_error: true` and `subtype: "success"`; the
real reason is then only in `result` ("Failed to authenticate: OAuth session expired
and could not be refreshed"). The old callers raised "... session failed (success)" and dropped
it.

    session_error(what, data, code, err) -> str   "<what> failed (<subtype>): <result text>"
    error_detail(data, code, err) -> str           the trimmed, secret-safe detail only
    clean(text, cap) -> str                        one line, capped, secrets replaced
    is_login_error(text, from_claude) -> bool      Claude Code's own logged-out words, in its output

Secret safety: the detail is model-CLI output, not model output, but it is still capped and passed
through secret_scan's patterns plus bearer and long-token masks before it reaches an exception,
a failure record, a log line or Telegram.
"""

from __future__ import annotations

import re

from agent_harbor.secret_scan import PATTERNS as _SECRET_PATTERNS

DETAIL_CAP = 300
REDACTED = "[REDACTED]"

_EXTRA_SECRETS = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
    re.compile(r"\b[A-Za-z0-9_-]{40,}\b"),  # long opaque tokens (keys, session ids)
)

# Fix 2 (review r1 should-fix 2): Claude Code's OWN words when its login is gone, and only in a
# text that came from Claude Code. "Your store session has expired", an IMAP "authentication
# failed", a connector's "401 Unauthorized" or "MCP server gmail: needs OAuth" are other systems'
# logins and must never open an outage (pause, alert). So: no bare oauth / session expired / 401.
LOGIN_RE = re.compile(
    "|".join(
        (
            r"failed to authenticate",
            r"oauth (session|token) (has )?expired",
            r"(please )?run /login\b",
            r"\bnot logged in\b",
            r"invalid api key",
        )
    ),
    re.IGNORECASE,
)
# The prefixes session_error writes for a failed `claude -p` run ("<what> session failed (",
# "claude run failed (", "cloud run failed (", "planning run failed (", "review run failed ("),
# plus the chat runner's older "claude reported an error (".
CLAUDE_RE = re.compile(r"\b(session|run) failed \(|claude reported an error \(", re.IGNORECASE)


def clean(text, cap: int = DETAIL_CAP) -> str:
    """One line, whitespace collapsed, secrets masked, at most `cap` characters."""
    s = " ".join(str(text or "").split())
    for rx in (*_SECRET_PATTERNS.values(), *_EXTRA_SECRETS):
        s = rx.sub(REDACTED, s)
    if len(s) > cap:
        s = s[: max(cap - 1, 0)].rstrip() + "…"
    return s


def error_detail(data, code=None, err: str | None = None) -> str:
    """The best available reason of a failed run: the JSON `result` text when is_error (Claude
    Code puts the real message there), else the last two stderr lines, else the exit code."""
    d = data if isinstance(data, dict) else {}
    res = d.get("result")
    if d.get("is_error") and isinstance(res, str) and res.strip():
        return clean(res)
    errs = d.get("errors")
    if isinstance(errs, list) and errs:
        return clean(" | ".join(str(e) for e in errs[:3]))
    tail = " | ".join((err or "").strip().splitlines()[-2:])
    if tail.strip():
        return clean(tail)
    if isinstance(res, str) and res.strip() and code not in (0, None):
        return clean(res)
    return "" if code in (0, None) else f"exit code {code}"


def session_error(what: str, data, code=None, err: str | None = None) -> str:
    """'<what> failed (<subtype or exit code>): <detail>' for an exception or a failure record."""
    d = data if isinstance(data, dict) else {}
    tag = d.get("subtype") or (f"exit {code}" if code not in (0, None) else "no JSON result" if not d else "")
    detail = error_detail(d, code, err)
    head = f"{what} failed ({clean(tag, 60)})" if tag else f"{what} failed"
    return f"{head}: {detail}" if detail and detail != f"exit code {code}" else head


def is_login_error(text, *, from_claude: bool = False) -> bool:
    """True when `text` is Claude Code saying it is logged out. `from_claude`: the caller knows the
    text is Claude Code's own (a run report's error subtype is set, or the raw JSON result);
    otherwise the text must carry one of session_error's prefixes."""
    if not isinstance(text, str) or not text or not LOGIN_RE.search(text):
        return False
    return from_claude or bool(CLAUDE_RE.search(text))
