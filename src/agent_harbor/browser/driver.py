"""The Chromium driver behind the host (the design notes; task 0107 B1).

`PlaywrightDriver` is the real one (imported lazily: Playwright exists only in the mini's main
venv, `browser` extra). Tests use a fake with the same methods; nothing in the test suite starts a
browser.

Launch: `launch_persistent_context(user_data_dir=<profile>)`, headless in the new headless mode
(`channel="chromium"`, the real Chrome browser, which trips fewer bot checks than the headless
shell), viewport 1280x800, flags `--renderer-process-limit=2 --disable-extensions
--js-flags=--max-old-space-size=512`. Browsers come from `PLAYWRIGHT_BROWSERS_PATH` under the app
dir (set by the launcher). Video and audio requests are aborted, and so are sub-requests to
non-public IP literals (guard.subrequest_allowed). Downloads: blocked for throwaway profiles,
else saved to the task's downloads dir on the internal disk.

Element refs: after every read the page's interactive elements get `data-harbor-ref="e<n>"`; the
snapshot lists ref, role, accessible name, tag, input type, autocomplete. Actions address an
element only by such a ref.
"""

from __future__ import annotations

import os
from pathlib import Path

from agent_harbor.browser import guard

FLAGS = ("--renderer-process-limit=2", "--disable-extensions", "--js-flags=--max-old-space-size=512")
VIEWPORT = {"width": 1280, "height": 800}
MEDIA_TYPES = ("media",)
MAX_HTML = 2_000_000

_SNAPSHOT_JS = r"""
() => {
  const sel = 'a[href],button,input,select,textarea,[role=button],[role=link],[role=checkbox],' +
              '[role=menuitem],[role=tab],[contenteditable=true],summary';
  const out = []; let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
    if (r.width === 0 || r.height === 0 || st.visibility === 'hidden' || st.display === 'none') continue;
    n += 1; if (n > 300) break;
    const ref = 'e' + n; el.setAttribute('data-harbor-ref', ref);
    const label = (el.labels && el.labels[0] && el.labels[0].innerText) || '';
    // a field's current value is never a name (it may be typed text): only button labels
    const isButton = el.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(el.type);
    const shown = (isButton && el.value) || '';
    const name = (el.getAttribute('aria-label') || label || el.innerText || shown ||
                  el.getAttribute('title') || el.getAttribute('placeholder') ||
                  el.getAttribute('alt') || '').trim();
    const form = el.form ? (el.form.getAttribute('action') || '') : '';
    out.push({ref, role: el.getAttribute('role') || el.tagName.toLowerCase(), name: name.slice(0, 120),
              tag: el.tagName.toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase(),
              autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
              href: el.getAttribute('href') ? String(el.href).split('?')[0].slice(0, 200) : '',
              form_action: form.split('?')[0].slice(0, 200)});
  }
  return out;
}
"""
_CARD_JS = r"""() => !!document.querySelector('[autocomplete^="cc-"]')"""


class PlaywrightDriver:
    """One persistent context with one page. Every call is bounded by an explicit timeout."""

    def __init__(self):
        self._pw = None
        self._ctx = None
        self.page = None  # B3's viewer attaches CDP screencast here (page.context.new_cdp_session)
        self.launch_args: list[str] = []

    def launch(self, profile_dir: Path, *, downloads_dir: Path | None, timeout_s: float = 30.0) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        kw = dict(
            user_data_dir=str(profile_dir),
            headless=True,
            channel="chromium",
            args=list(FLAGS),
            viewport=VIEWPORT,
            accept_downloads=downloads_dir is not None,
            timeout=timeout_s * 1000,
        )
        if downloads_dir is not None:
            kw["downloads_path"] = str(downloads_dir)
        self._ctx = self._pw.chromium.launch_persistent_context(**kw)
        self._ctx.route("**/*", self._route)
        self.page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self.launch_args = list(FLAGS)

    def _route(self, route, request):
        if request.resource_type in MEDIA_TYPES or not guard.subrequest_allowed(request.url):
            return route.abort()
        return route.continue_()

    def goto(self, url: str, timeout_s: float) -> None:
        self.page.goto(url, timeout=timeout_s * 1000, wait_until="domcontentloaded")

    def info(self) -> dict:
        p = self.page
        html = ""
        try:
            html = p.content()[:MAX_HTML]
        except Exception:  # noqa: BLE001 - a page in navigation has no content yet
            pass
        try:
            card = bool(p.evaluate(_CARD_JS))
        except Exception:  # noqa: BLE001
            card = False
        return {
            "url": p.url,
            "title": p.title(),
            "html": html,
            "frames": [f.url for f in p.frames],
            "card_fields": card,
        }

    def text(self, limit: int) -> str:
        try:
            return self.page.inner_text("body", timeout=5000)[:limit]
        except Exception:  # noqa: BLE001
            return ""

    def snapshot(self) -> list[dict]:
        try:
            return list(self.page.evaluate(_SNAPSHOT_JS))
        except Exception:  # noqa: BLE001
            return []

    def _loc(self, ref: str):
        return self.page.locator(f'[data-harbor-ref="{ref}"]')

    def click(self, ref: str, timeout_s: float) -> None:
        self._loc(ref).click(timeout=timeout_s * 1000)

    def type(self, ref: str, text: str, timeout_s: float) -> None:
        self._loc(ref).fill(text, timeout=timeout_s * 1000)

    def select(self, ref: str, value: str, timeout_s: float) -> None:
        self._loc(ref).select_option(value, timeout=timeout_s * 1000)

    def screenshot(self, path: Path) -> None:
        self.page.screenshot(path=str(path), timeout=10_000)
        os.chmod(path, 0o600)

    def wait(self, seconds: float) -> None:
        self.page.wait_for_timeout(seconds * 1000)

    def close(self) -> None:
        try:
            if self._ctx is not None:
                self._ctx.close()
        finally:
            if self._pw is not None:
                self._pw.stop()
            self._ctx = self._pw = self.page = None


def playwright_installed() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("playwright") is not None
    except (ImportError, ValueError):
        return False


def chromium_present(browsers: Path) -> Path | None:
    """The Chromium app under PLAYWRIGHT_BROWSERS_PATH (`chromium-<rev>/chrome-mac*/...`), or None.
    Never runs it."""
    try:
        for d in sorted(Path(browsers).glob("chromium-*"), reverse=True):
            for app in d.glob("chrome-mac*/*.app"):
                return app
    except OSError:
        return None
    return None
