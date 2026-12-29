"""Human-check detector (the design notes; task 0107 B1). Plain code, no model.

Runs after every navigation and action on the page's URL, title, HTML and frame URLs:
- captcha: reCAPTCHA, hCaptcha, Cloudflare Turnstile, Arkose/FunCaptcha, DataDome frames or scripts;
- verify: interstitials ("Just a moment", "verify you are human", "are you a robot", "unusual
  traffic", "press and hold"), English and Spanish;
- login: an `input[type=password]`, a one-time-code field, or a known login URL.
The agent never types a password or a one-time code; on a hit the op answers
`needs_human: <kind>` and the model calls `browser_takeover` (B2).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

CAPTCHA = re.compile(
    r"google\.com/recaptcha|recaptcha\.net/recaptcha|/recaptcha/api|hcaptcha\.com|"
    r"challenges\.cloudflare\.com|arkoselabs\.com|funcaptcha\.com|geo\.captcha-delivery\.com",
    re.IGNORECASE,
)
VERIFY_TITLE = re.compile(r"just a moment|un momento|attention required|one more step", re.IGNORECASE)
VERIFY_TEXT = re.compile(
    r"verify (?:that )?you(?:'re| are) (?:a )?human|are you a robot|unusual traffic|press (?:&|and) hold|"
    r"verifica(?:r)? que eres (?:un )?humano|confirma que eres (?:un )?humano|¿?eres un robot|"
    r"tr[aá]fico inusual|mant[eé]n presionado|checking your browser|comprobando (?:tu|su) navegador",
    re.IGNORECASE,
)
PASSWORD_INPUT = re.compile(r"<input\b[^>]*\btype\s*=\s*[\"']?password\b", re.IGNORECASE)
OTP_INPUT = re.compile(r"\bautocomplete\s*=\s*[\"']?one-time-code\b", re.IGNORECASE)
LOGIN_HOSTS = ("accounts.google.com", "appleid.apple.com", "login.microsoftonline.com", "login.live.com")
LOGIN_PATH = re.compile(
    r"/(?:log-?in|sign-?in|signin|auth/login|account/login|iniciar-sesion)(?:/|$|\.)", re.IGNORECASE
)
KINDS = ("captcha", "login", "verify")


def detect(url: str, title: str, html: str, frame_urls: Iterable[str] = ()) -> str | None:
    html = html or ""
    frames = " ".join(frame_urls or ())
    if CAPTCHA.search(frames) or CAPTCHA.search(html):
        return "captcha"
    if VERIFY_TITLE.search(title or "") or VERIFY_TEXT.search(_visible_text(html)):
        return "verify"
    if PASSWORD_INPUT.search(html) or OTP_INPUT.search(html):
        return "login"
    try:
        p = urlsplit(url or "")
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if host in LOGIN_HOSTS or LOGIN_PATH.search(p.path or ""):
        return "login"
    return None


_TAGS = re.compile(r"<script\b.*?</script>|<style\b.*?</style>|<[^>]+>", re.IGNORECASE | re.DOTALL)


def _visible_text(html: str) -> str:
    return _TAGS.sub(" ", html[:2_000_000])
