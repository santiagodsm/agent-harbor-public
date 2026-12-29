"""The takeover Ask card (the design notes; task 0110 B2).

Text and buttons of the Telegram card for an Ask of kind `takeover`, rendered by the coordinator
(browser/takeover.py `park`) from the checked site and reason, never from model text:

    Shelly needs you on example.com: a CAPTCHA. Take over, then tap Hand back.
    [Take over]   web_app button, URL https://<viewer host>:<https port>/browser/?t=<raw token>
    [Skip]        ask:<id>:o0:<hash>   (the agent goes on without the site; the run resumes)
    [Stop the task] ask:<id>:x:<hash>

The raw token exists only in the button URL (the grant row keeps its sha256). Viewer host: env
HARBOR_BROWSER_VIEWER_HOST (the mini's tailnet name, e.g. mac-mini.<tailnet>.ts.net), else
the host of our `/browser` serve entry as the browser host recorded it in
`<home>/config/browser-ports.json` (0117 I2: the coordinator never runs tailscale itself). The
HTTPS port is the one recorded there too (default 8443). Without a viewer host
the card has no [Take over] button and says the live view is not set up; [Skip] still works.
B3 (0111) owns the viewer page and may replace `viewer_url` (one function).
"""

from __future__ import annotations

import json
import logging
import os
import re
from urllib.parse import quote

log = logging.getLogger("agent_harbor.browser.takeover_card")

SKIP = "Skip"
TAKE_OVER = "Take over"
REASON_TEXT = {
    "captcha": "a CAPTCHA",
    "login": "a login (password or one-time code)",
    "verify": "a human check",
}
_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
VIEWER_PATH = "/browser/"
_viewer_cache: dict = {}  # kept for callers that clear it; nothing is cached now


def question(site: str, reason: str) -> str:
    """The Ask row's question (also what the payload hash covers)."""
    return f"Take over on {site}: {REASON_TEXT.get(reason, reason)}"


def text(label: str, site: str, reason: str, *, has_button: bool) -> str:
    lines = [
        f"{label} needs you on {site}: {REASON_TEXT.get(reason, reason)}. Take over, then tap Hand back.",
        "Tailscale must be on on your iPhone for the page to load. The agent is paused and cannot act "
        "while you are in the page; what you click there is your own act.",
        "Skip: the agent goes on without this site. After 20 minutes without an answer it goes on the same "
        "way. A takeover is never an approval: paying, buying, changing settings or sending still needs one.",
    ]
    if not has_button:
        lines.insert(1, "The live view is not set up on the mini yet, so there is no Take over button.")
    lines.append("Never send passwords or codes here.")
    return "\n\n".join(lines)


def buttons(ask_id: int, payload_hash: str, url: str | None) -> dict:
    from agent_harbor import ask

    rows: list[list[dict]] = []
    if url:
        rows.append([{"text": TAKE_OVER, "web_app": {"url": url}}])
    rows.append([{"text": SKIP, "callback_data": ask.callback(ask_id, "o0", payload_hash)}])
    rows.append([{"text": "Stop the task", "callback_data": ask.callback(ask_id, "x", payload_hash)}])
    return {"inline_keyboard": rows}


def without_viewer(markup_json: str | None) -> str | None:
    """The stored markup with the web_app button removed (the token leaves the outbox row once the
    grant is closed)."""
    if not markup_json:
        return markup_json
    try:
        m = json.loads(markup_json)
        rows = [[b for b in row if "web_app" not in b] for row in m.get("inline_keyboard", [])]
        return json.dumps({"inline_keyboard": [r for r in rows if r]}, sort_keys=True)
    except (ValueError, AttributeError, TypeError):
        return None


# ---- the viewer URL ----------------------------------------------------------------------------------


def viewer_base(home=None, env=None) -> str | None:
    """https://<host>[:port] or None. Plain reads only (env, browser-ports.json): the coordinator
    calls this before its transaction and never starts a process (Rule 1)."""
    from agent_harbor.browser import paths

    env = os.environ if env is None else env
    h = paths.home(env) if home is None else home
    rec = paths.recorded(paths.ports_file(h))
    host = str(env.get("HARBOR_BROWSER_VIEWER_HOST") or rec.get("host") or "").strip().lower().rstrip(".")
    if not host or not _HOST.match(host):
        return None
    port = rec.get("https") or 8443
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 8443
    return f"https://{host}" + ("" if port == 443 else f":{port}")


def viewer_url(base: str | None, token: str) -> str | None:
    """The Mini App URL B3's viewer serves (browser/viewer.py: GET /browser/t/<token>). 0117 I2:
    the one builder; coordinator/browser_api.viewer_url (the [Watch] card) uses it too."""
    if not base:
        return None
    return f"{base}{VIEWER_PATH}t/{quote(token, safe='')}"
