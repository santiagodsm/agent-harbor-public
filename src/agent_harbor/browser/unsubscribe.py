"""The unsubscribe browser fallback (handoff 2026-10-29 item 2 safety rule; browser design 8; task
0110 B2).

Called by the mail actions worker (mail_actions_worker.browser_open) only for a legitimate sender
with no List-Unsubscribe header, with the page link X1 took from the HTML source by code. It runs in
a THROWAWAY profile (no logins, downloads blocked, deleted after) and goes through the same gates as
any agent action (gates.check: a purchase, settings, send or download step is refused; the
unsubscribe flow has no task, so no approval can ever open it).

At most ONE confirm click. The run stops and tells him (Result ok False, the site only, never the
link, which may carry a token) when the page:
- needs a human (CAPTCHA, login, 2FA, "verify you are human"): no takeover from here;
- has any field to fill or choose (text, email, checkbox, radio, select, textarea): a preferences
  form is more than one click;
- has no single clear confirm button (none, or more than one);
- after the one click is not confirmed, or asks for anything else.
Page text is T3: it is only matched against fixed confirm / done word lists, never followed.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from agent_harbor.awareness._contract import Result
from agent_harbor.browser import gates

_CONFIRM = re.compile(
    r"^(?:yes[,!.]?\s+)?(?:please\s+)?(?:confirm\s+)?(?:"
    r"unsubscribe(?:\s+me)?(?:\s+(?:now|from\s+(?:all|this\s+list|all\s+(?:emails|mailings|lists))))?|"
    r"confirm(?:\s+unsubscribe)?|opt[\s-]*out|remove\s+me|stop\s+(?:all\s+)?emails|"
    r"darse\s+de\s+baja|darme\s+de\s+baja|dar\s+de\s+baja|confirmar(?:\s+baja)?|"
    r"cancelar\s+(?:la\s+)?suscripci[oó]n|desuscribir(?:me|se)?|s[ií][,]?\s+darme\s+de\s+baja"
    r")[.!]?$",
    re.IGNORECASE,
)
_DONE = re.compile(
    r"you(?:'ve| have) been (?:successfully )?(?:unsubscribed|removed)|you are (?:now )?unsubscribed|"
    r"(?:successfully|been) unsubscribed|unsubscribe(?:d)? successful|you will no longer receive|"
    r"you won't receive|has been removed from (?:our|the|this) (?:mailing )?list|"
    r"(?:se|te) ha(?:s)? dado de baja|has sido dad[oa] de baja|ya no recibir[aá]s|baja confirmada|"
    r"suscripci[oó]n cancelada|se ha cancelado (?:tu|su) suscripci[oó]n",
    re.IGNORECASE,
)
FIELD_TYPES = ("text", "email", "checkbox", "radio", "search", "tel", "number", "password")
FIELD_ROLES = ("checkbox", "textarea", "select", "input", "radio", "combobox", "switch")


def _site(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "the site").lower()
    except ValueError:
        return "the site"


def _stop(site: str, why: str, data: dict | None = None) -> Result:
    return Result(
        False,
        f"Stopped on {site}: {why}. The unsubscribe page asks for more than one confirm click, so I did "
        "not go on; open the email's unsubscribe link yourself if you still want off this list.",
        {"stopped": why, "site": site, **(data or {})},
    )


def _is_field(e: dict) -> bool:
    tag = str(e.get("tag") or "").lower()
    typ = str(e.get("type") or "").lower()
    role = str(e.get("role") or "").lower()
    if tag in ("select", "textarea") or role in ("checkbox", "radio", "combobox", "switch", "textarea"):
        return True
    return tag == "input" and (typ in FIELD_TYPES or typ == "")


def _clickable(e: dict) -> bool:
    tag = str(e.get("tag") or "").lower()
    typ = str(e.get("type") or "").lower()
    role = str(e.get("role") or "").lower()
    return (
        tag in ("button", "a")
        or role in ("button", "link")
        or (tag == "input" and typ in ("submit", "button"))
    )


def done(text: str) -> bool:
    return bool(_DONE.search(gates.norm(text)))


def run(person: str, scope: str, url: str, *, task_id: int | None = None, timeout_s: float = 30) -> Result:
    from agent_harbor.browser import api

    site = _site(url)
    r = api.open(person, scope, url, task_id=task_id, throwaway=True, timeout_s=timeout_s)
    if not r.ok:
        return r
    try:
        if r.data.get("needs_human"):
            return _stop(site, f"the page needs a human ({r.data['needs_human']})")
        page = api.read(person, scope, task_id=task_id)
        if not page.ok:
            return page
        if page.data.get("needs_human"):
            return _stop(site, f"the page needs a human ({page.data['needs_human']})")
        if done(str(page.data.get("text") or "")):
            return Result(
                True,
                f"Unsubscribed on {site} (the page confirmed it on opening).",
                {"site": site, "clicks": 0},
            )
        els = [e for e in page.data.get("elements") or [] if isinstance(e, dict)]
        if any(_is_field(e) for e in els):
            return _stop(site, "the page has a form to fill or choose")
        hits = [e for e in els if _clickable(e) and _CONFIRM.match(gates.norm(e.get("name") or ""))]
        if len(hits) != 1:
            return _stop(
                site, "no single clear confirm button" if not hits else "more than one possible button"
            )
        a = api.act(person, scope, task_id=task_id, op="click", ref=str(hits[0].get("ref") or ""))
        if not a.ok:
            if a.data.get("needs_approval"):
                return _stop(
                    site, "the button needs an approval (it looks like a purchase, settings or send step)"
                )
            if a.data.get("needs_human"):
                return _stop(site, f"the page needs a human ({a.data['needs_human']})")
            return _stop(site, "the click did not work")
        if a.data.get("needs_human"):
            return _stop(site, f"after the click the page needs a human ({a.data['needs_human']})")
        after = api.read(person, scope, task_id=task_id)
        if after.ok and done(str(after.data.get("text") or "")):
            return Result(True, f"Unsubscribed on {site} (one confirm click; the page confirmed it).",
                          {"site": site, "clicks": 1})  # fmt: skip
        return _stop(site, "after one confirm click the page did not confirm the unsubscribe", {"clicks": 1})
    finally:
        try:
            api.close(person, scope, task_id=task_id, reason="done")
        except Exception:  # noqa: BLE001 - the throwaway host also closes itself (idle, reaper)
            pass
