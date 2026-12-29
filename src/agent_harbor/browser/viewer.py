"""The browser viewer: live screen and input relay for takeover, view only for watch
(the design notes, 7.2-7.5; task 0111 B3).

The host (browser/host.py, B1) calls `attach(host, sock)` with the backend socket it already bound
on 127.0.0.1:<recorded backend port> after the 6.1 port check. This module never binds, never
picks a port and never touches `tailscale serve`; it only serves on that socket, which tailscaled
proxies as `https://<mini>:<recorded https port>/browser/...` inside the tailnet.

Routes (all under /browser, the serve path):
  GET  /browser/t/<token>       the Mini App page (static; token read by the page from its URL)
  GET  /browser/static/<file>   viewer.js / viewer.css
  POST /browser/api/session     {token, init_data} -> the coordinator verifies (action open) ->
                                a session secret (32 random bytes, only in the page's memory)
  POST /browser/api/action      {secret, init_data, action}: back, reload, hand_back, extend
  GET  /browser/api/ws          websocket; first message {type: auth, secret, init_data}, fully
                                verified; then JPEG frames out, input in (takeover only)

Every HTTP request carries the initData and is re-verified through the coordinator
(`POST /v1/browser/verify` with the worker token; the bot token never leaves the coordinator); a
positive answer for the same initData string is cached for 60 s. The `Tailscale-User-Login` header
must be present (tailscaled sets it) and equal HARBOR_BROWSER_TAILNET_LOGIN when that is set; the
coordinator pins the first login of a grant. Watch sessions are view only ON THE SERVER: every
input, key, scroll, back, reload, hand-back and extension from them is dropped and audited.

Frames: the page is captured with CDP `Page.captureScreenshot` (JPEG quality 60, the 1280 px
viewport) at most 8 times a second, only while a viewer socket is open; every Playwright call runs
on the host's main thread through `host.submit`. (Polling instead of `Page.startScreencast`:
the sync Playwright API delivers CDP events only while the main thread is inside a Playwright
call, and the host idles in select between ops.) The host loop drains submitted work after each
select; `_wake` nudges it through its own unix socket so frames are not held to one a second.

Gates of B1 are honoured: the memory "shed" hook stops the frames first; nothing runs once the
host is closing; at most one viewer socket per host (a new one replaces the old); the socket
closes when the session expires (15 minutes from first open, one +15 min extension for
takeover, never past the host deadline), when the grant is handed back, or when the host closes.
No URL bar: the viewer never navigates anywhere but back and reload. Frames are never saved.
Audit rows never hold typed text, keys, initData, tokens or secrets.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor.browser import audit as A
from agent_harbor.browser import paths

log = logging.getLogger("agent_harbor.browser.viewer")

STATIC = Path(__file__).with_name("viewer_static")
STATIC_FILES = {"viewer.js": "text/javascript; charset=utf-8", "viewer.css": "text/css; charset=utf-8"}
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$")
FPS = 8
JPEG_QUALITY = 60
CACHE_S = 60.0
RECHECK_S = 20.0  # a live socket re-checks its grant (Skip, Stop, Ask expiry close it)
REQ_MAX = 16 * 1024
BODY_MAX = 64 * 1024
WS_MAX = 64 * 1024
WS_AUTH_S = 5.0
READ_S = 10.0
OP_TIMEOUT_S = 5.0
NAV_TIMEOUT_S = 15.0
COORD_TIMEOUT_S = 10.0
TEXT_MAX = 2000
SCROLL_MAX = 2000
MAX_CONNS = 16
MAX_REFUSAL_AUDITS = 50
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
INPUT_TYPES = ("tap", "drag", "text", "key", "scroll")
ACTIONS = ("back", "reload", "hand_back", "extend")
# keys the Mini App may send (design 7.3): name -> (code, windowsVirtualKeyCode)
KEYS = {
    "Enter": ("Enter", 13),
    "Tab": ("Tab", 9),
    "Backspace": ("Backspace", 8),
    "ArrowLeft": ("ArrowLeft", 37),
    "ArrowUp": ("ArrowUp", 38),
    "ArrowRight": ("ArrowRight", 39),
    "ArrowDown": ("ArrowDown", 40),
}
CLOSE_EXPIRED, CLOSE_BROWSER, CLOSE_HANDED_BACK, CLOSE_REPLACED, CLOSE_REFUSED = 4001, 4002, 4003, 4004, 4005

_VIEWERS: list[Viewer] = []  # the attached viewer (one host per process); tests read it


# ---- coordinator client ---------------------------------------------------------------------------


class CoordinatorClient:
    """POST /v1/browser/verify and /grant on the coordinator (127.0.0.1:8740 on the mini) with the
    worker's bearer token from the Keychain. Any failure answers {"ok": False} (fail closed)."""

    def __init__(self, url: str | None = None, token_reader=None, timeout_s: float = COORD_TIMEOUT_S):
        self.url = (url or os.environ.get("HARBOR_COORDINATOR_URL") or "http://127.0.0.1:8740").rstrip("/")
        self._reader = token_reader
        self._token: str | None = None
        self.timeout_s = timeout_s

    def _bearer(self) -> str | None:
        if self._token is None:
            try:
                if self._reader is not None:
                    self._token = self._reader()
                else:
                    from agent_harbor.worker.keychain import read_token

                    self._token = read_token("agent-harbor-worker-token")
            except Exception as e:  # noqa: BLE001 - no token: every check fails closed
                log.warning("worker token unavailable: %s", type(e).__name__)
                return None
        return self._token

    def post(self, path: str, body: dict) -> dict:
        tok = self._bearer()
        if not tok:
            return {"ok": False, "reason": "no worker token"}
        try:
            import httpx

            r = httpx.post(
                self.url + path,
                json=body,
                headers={"Authorization": f"Bearer {tok}"},
                timeout=self.timeout_s,
                follow_redirects=False,
            )
            data = r.json()
        except Exception as e:  # noqa: BLE001
            log.warning("coordinator %s failed: %s", path, type(e).__name__)
            return {"ok": False, "reason": "coordinator unreachable"}
        if not isinstance(data, dict):
            return {"ok": False, "reason": "bad answer"}
        if r.status_code != 200:
            return {"ok": False, "reason": str(data.get("reason") or data.get("detail") or r.status_code)}
        return data

    def verify(self, body: dict) -> dict:
        return self.post("/v1/browser/verify", body)

    def grant(self, body: dict) -> dict:
        return self.post("/v1/browser/grant", body)


# ---- sessions --------------------------------------------------------------------------------------


@dataclass
class Session:
    secret: str
    token: str
    mode: str  # takeover | watch (from the coordinator's grant, never from the page)
    grant_id: int
    site: str
    expires: float
    user_id: int | None
    login: str | None
    ws: object | None = None
    closed: str | None = None
    refusals: int = 0
    extended: bool = False
    init_data: str = ""  # the socket's auth initData, for the grant re-check (review r1 sf10)
    rechecked: float = 0.0

    def left(self, now: float) -> int:
        return max(0, int(self.expires - now))


@dataclass
class Response:
    status: int
    body: bytes = b""
    ctype: str = "application/json"
    headers: dict = field(default_factory=dict)


def _json(status: int, obj: dict) -> Response:
    return Response(status, json.dumps(obj).encode())


# ---- page operations on the host's main thread -----------------------------------------------------


class PageOps:
    """Every Playwright/CDP call goes through host.submit (Playwright is not thread safe)."""

    def __init__(self, host, wake=None):
        self.host = host
        self._cdp = None
        self._cdp_page = None
        self._wake = wake or (lambda: _wake(host))

    def run(self, fn, timeout_s: float = OP_TIMEOUT_S):
        fut = self.host.submit(fn)
        self._wake()
        return fut.result(timeout=timeout_s)

    def _cdp_session(self):  # main thread only
        page = self.host.driver.page
        if page is None:
            raise RuntimeError("no page")
        if self._cdp is None or self._cdp_page is not page:
            self._cdp = page.context.new_cdp_session(page)
            self._cdp_page = page
        return self._cdp

    def _viewport(self, page) -> tuple[int, int]:
        vs = getattr(page, "viewport_size", None) or {}
        return int(vs.get("width") or 1280), int(vs.get("height") or 800)

    def capture(self) -> bytes:
        def fn():
            r = self._cdp_session().send(
                "Page.captureScreenshot", {"format": "jpeg", "quality": JPEG_QUALITY, "fromSurface": True}
            )
            return base64.b64decode(r.get("data") or "")

        return self.run(fn)

    def state(self) -> dict:
        def fn():
            p = self.host.driver.page
            try:
                title = p.title()
            except Exception:  # noqa: BLE001 - a page in navigation
                title = ""
            return {"url": A.safe_url(p.url), "title": str(title or "")[:200]}

        return self.run(fn)

    def _mouse(self, cdp, kind: str, x: float, y: float, **extra) -> None:
        cdp.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **extra})

    def tap(self, nx: float, ny: float) -> None:
        def fn():
            cdp = self._cdp_session()
            w, h = self._viewport(self.host.driver.page)
            x, y = nx * w, ny * h
            self._mouse(cdp, "mouseMoved", x, y)
            self._mouse(cdp, "mousePressed", x, y, button="left", clickCount=1)
            self._mouse(cdp, "mouseReleased", x, y, button="left", clickCount=1)

        self.run(fn)

    def drag(self, a: tuple[float, float], b: tuple[float, float]) -> None:
        def fn():
            cdp = self._cdp_session()
            w, h = self._viewport(self.host.driver.page)
            x0, y0, x1, y1 = a[0] * w, a[1] * h, b[0] * w, b[1] * h
            self._mouse(cdp, "mousePressed", x0, y0, button="left", clickCount=1)
            for i in range(1, 6):
                t = i / 5
                self._mouse(cdp, "mouseMoved", x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, button="left")
            self._mouse(cdp, "mouseReleased", x1, y1, button="left", clickCount=1)

        self.run(fn)

    def scroll(self, dy: float, nx: float = 0.5, ny: float = 0.5) -> None:
        def fn():
            cdp = self._cdp_session()
            w, h = self._viewport(self.host.driver.page)
            self._mouse(cdp, "mouseWheel", nx * w, ny * h, deltaX=0, deltaY=dy)

        self.run(fn)

    def text(self, s: str) -> None:
        self.run(lambda: self._cdp_session().send("Input.insertText", {"text": s}))

    def key(self, name: str) -> None:
        code, vk = KEYS[name]

        def fn():
            cdp = self._cdp_session()
            for kind in ("keyDown", "keyUp"):
                ev = {"type": kind, "key": name, "code": code, "windowsVirtualKeyCode": vk}
                if kind == "keyDown" and name == "Enter":
                    ev["text"] = "\r"
                cdp.send("Input.dispatchKeyEvent", ev)

        self.run(fn)

    def back(self) -> None:
        self.run(lambda: self.host.driver.page.go_back(timeout=NAV_TIMEOUT_S * 1000), NAV_TIMEOUT_S + 2)

    def reload(self) -> None:
        self.run(lambda: self.host.driver.page.reload(timeout=NAV_TIMEOUT_S * 1000), NAV_TIMEOUT_S + 2)

    def human_state(self) -> str:
        """The one-line state for hand back (design 7.4): the detector re-run on the page."""

        def fn():
            info = self.host.driver.info()
            hit = self.host.detect(
                info.get("url", ""), info.get("title", ""), info.get("html", ""), info.get("frames", ())
            )
            title = " ".join(str(info.get("title") or "").split())[:120]
            return f"page now: {title or '(no title)'}, human check gone: {'no' if hit else 'yes'}"

        return self.run(fn, NAV_TIMEOUT_S)


def _wake(host) -> None:
    """Make the host's select loop drain submitted work now (its own unix socket; a request of
    `null` is answered "bad request" without touching the idle timer)."""
    w = getattr(host, "wake", None)
    if callable(w):
        w()
        return
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(str(paths.run_dir(Path(host.spec.home)) / "host.sock"))
            s.sendall(b"null\n")
        finally:
            s.close()
    except OSError:
        pass  # the loop still drains within a second


# ---- websocket framing (RFC 6455, server side) ------------------------------------------------------


class WSClosed(Exception):
    pass


def _recv_exact(conn, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise WSClosed("peer closed")
        buf += chunk
    return buf


def ws_recv(conn) -> tuple[int, bytes]:
    """One client frame: (opcode, payload). Client frames must be masked, final and small."""
    b0, b1 = _recv_exact(conn, 2)
    fin, op, masked, n = b0 & 0x80, b0 & 0x0F, b1 & 0x80, b1 & 0x7F
    if not fin or not masked:
        raise WSClosed("fragmented or unmasked frame")
    if n == 126:
        (n,) = struct.unpack("!H", _recv_exact(conn, 2))
    elif n == 127:
        (n,) = struct.unpack("!Q", _recv_exact(conn, 8))
    if n > WS_MAX:
        raise WSClosed("frame too large")
    mask = _recv_exact(conn, 4)
    data = bytearray(_recv_exact(conn, n))
    for i in range(n):
        data[i] ^= mask[i % 4]
    return op, bytes(data)


def ws_frame(op: int, payload: bytes) -> bytes:
    n = len(payload)
    head = bytes([0x80 | op])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


class WSConn:
    def __init__(self, conn):
        self.conn = conn
        self.lock = threading.Lock()
        self.closed = False

    def send(self, op: int, payload: bytes) -> None:
        with self.lock:
            if self.closed:
                raise WSClosed("closed")
            self.conn.sendall(ws_frame(op, payload))

    def send_json(self, obj: dict) -> None:
        self.send(0x1, json.dumps(obj).encode())

    def close(self, code: int = 1000, reason: str = "") -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            try:
                self.conn.sendall(ws_frame(0x8, struct.pack("!H", code) + reason.encode()[:100]))
            except OSError:
                pass
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


# ---- the viewer -------------------------------------------------------------------------------------


class Viewer:
    def __init__(self, host, sock=None, *, client=None, ops=None, clock=time.time, login_env=None):
        self.host = host
        self.sock = sock
        self.client = client or CoordinatorClient()
        self.ops = ops or PageOps(host)
        self.clock = clock
        env = os.environ if login_env is None else login_env
        self.expected_login = (env.get("HARBOR_BROWSER_TAILNET_LOGIN") or "").strip() or None
        self.sessions: dict[str, Session] = {}
        self.lock = threading.Lock()
        self.paused = False  # memory shed: frames stopped
        self.stop = threading.Event()
        self._cache: dict[str, tuple[float, dict]] = {}
        self._conns = threading.BoundedSemaphore(MAX_CONNS)

    # -- identity of every coordinator call --

    def _who(self) -> dict:
        s = self.host.spec
        return {"person": s.person, "scope": s.scope, "task_id": s.task_id}

    def _audit(self, operation: str, result: str = "ok", **meta) -> None:
        try:
            self.host.audit.event(operation, result, **meta)
        except Exception as e:  # noqa: BLE001 - audit must never break the viewer
            log.warning("viewer audit failed: %s", type(e).__name__)

    def _login(self, headers: dict) -> tuple[str | None, str | None]:
        """(login, refusal reason)."""
        login = (headers.get("tailscale-user-login") or "").strip()
        if not login:
            return None, "no tailnet login"
        if self.expected_login is not None and not hmac.compare_digest(login, self.expected_login):
            return None, "tailnet login not allowed"
        return login, None

    def _verify(self, token: str, init_data: str, action: str, login: str | None, state: str = "") -> dict:
        if self.host.spec.task_id is None:
            return {"ok": False, "reason": "no task"}
        key = None
        if action == "check":  # the 60 s cache is only for repeat checks of one initData string
            key = hashlib.sha256(f"{token}\n{init_data}\n{login}".encode()).hexdigest()
            hit = self._cache.get(key)
            if hit is not None and hit[0] > self.clock():
                return hit[1]
        body = {
            **self._who(),
            "token": token,
            "init_data": init_data,
            "action": action,
            "tailnet_login": login,
        }
        if state:
            body["state"] = state[:300]
        r = self.client.verify(body)
        if key is not None and r.get("ok"):
            self._cache[key] = (self.clock() + CACHE_S, r)
            if len(self._cache) > 256:
                now = self.clock()
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        return r

    def _expiry(self, r: dict) -> float:
        try:
            e = float(r.get("expires_at"))
        except (TypeError, ValueError):
            e = self.clock()
        return min(e, float(self.host.spec.deadline))

    def _find(self, secret) -> Session | None:
        if not isinstance(secret, str) or not secret:
            return None
        with self.lock:
            for k, s in self.sessions.items():
                if hmac.compare_digest(k, secret):
                    return s
        return None

    def _refused(self, s: Session | None, what: str, reason: str) -> None:
        if s is not None:
            s.refusals += 1
            if s.refusals > MAX_REFUSAL_AUDITS:
                return
        self._audit(
            "browser.viewer",
            "refused",
            what=what,
            reason=reason,
            mode=s.mode if s else None,
            grant_id=s.grant_id if s else None,
        )

    def _end(self, s: Session, why: str, code: int) -> None:
        s.closed = why
        ws = s.ws
        if ws is not None:
            ws.close(code, why)
        with self.lock:
            self.sessions.pop(s.secret, None)

    # -- memory hook (design 4.2): the screencast is the first thing stopped --

    def shed(self) -> None:
        self.paused = True
        for s in list(self.sessions.values()):
            ws = s.ws
            if ws is not None:
                try:
                    ws.send_json({"type": "notice", "text": "Screen paused: the mini is short of memory."})
                except (OSError, WSClosed):
                    pass

    # -- HTTP --

    def handle_http(self, method: str, path: str, headers: dict, body: bytes) -> Response:
        if self.host.closed is not None:
            return _json(503, {"ok": False, "reason": "browser closed"})
        path = path.split("?", 1)[0]
        if method == "GET" and path.startswith("/browser/t/"):
            if not TOKEN_RE.fullmatch(path[len("/browser/t/") :]):
                return _json(404, {"ok": False})
            return self._page(headers)
        if method == "GET" and path.startswith("/browser/static/"):
            name = path[len("/browser/static/") :]
            if name not in STATIC_FILES:
                return _json(404, {"ok": False})
            return Response(
                200,
                (STATIC / name).read_bytes(),
                STATIC_FILES[name],
                {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        if method != "POST" or path not in ("/browser/api/session", "/browser/api/action"):
            return _json(404, {"ok": False})
        login, why = self._login(headers)
        if why:
            self._refused(None, path.rsplit("/", 1)[-1], why)
            return _json(403, {"ok": False, "reason": why})
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return _json(400, {"ok": False, "reason": "bad request"})
        if path.endswith("/session"):
            return self._open(data, login)
        return self._action(data, login)

    def _page(self, headers: dict) -> Response:
        host = headers.get("host", "")
        ws_src = f" wss://{host}" if HOST_RE.fullmatch(host or "") else ""
        csp = (
            "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self';"
            f" img-src blob:; connect-src 'self'{ws_src}; base-uri 'none'; form-action 'none';"
            " frame-ancestors https://web.telegram.org"
        )
        return Response(
            200,
            (STATIC / "index.html").read_bytes(),
            "text/html; charset=utf-8",
            {
                "Content-Security-Policy": csp,
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def _open(self, data: dict, login: str | None) -> Response:
        token, init = data.get("token"), data.get("init_data")
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token) or not isinstance(init, str):
            self._refused(None, "session", "bad request")
            return _json(403, {"ok": False, "reason": "refused"})
        r = self._verify(token, init, "open", login)
        if not r.get("ok") or r.get("mode") not in ("takeover", "watch"):
            self._refused(None, "session", str(r.get("reason") or "refused")[:100])
            return _json(403, {"ok": False, "reason": str(r.get("reason") or "refused")[:100]})
        s = Session(
            secret=secrets.token_urlsafe(32),
            token=token,
            mode=r["mode"],
            grant_id=int(r.get("grant_id") or 0),
            site=str(r.get("site") or ""),
            expires=self._expiry(r),
            user_id=r.get("user_id"),
            login=login,
            extended=bool(r.get("extended")),
        )
        with self.lock:
            old = [o for o in self.sessions.values() if o.grant_id == s.grant_id]
            self.sessions[s.secret] = s
        for o in old:  # a reopen of the same grant replaces the old session
            self._end(o, "replaced", CLOSE_REPLACED)
        self._audit("browser.viewer", "open", mode=s.mode, grant_id=s.grant_id)
        return _json(
            200,
            {
                "ok": True,
                "secret": s.secret,
                "mode": s.mode,
                "site": s.site,
                "left": s.left(self.clock()),
                "can_extend": s.mode == "takeover" and not s.extended,
            },
        )

    def _session_for(
        self, data: dict, login: str | None, what: str
    ) -> tuple[Session | None, Response | None]:
        s = self._find(data.get("secret"))
        init = data.get("init_data")
        if s is None or not isinstance(init, str):
            self._refused(None, what, "no session")
            return None, _json(403, {"ok": False, "reason": "no session"})
        if self.clock() >= s.expires:
            self._end(s, "session expired", CLOSE_EXPIRED)
            return None, _json(403, {"ok": False, "reason": "session expired"})
        if s.login is not None and login != s.login:
            self._refused(s, what, "tailnet login changed")
            return None, _json(403, {"ok": False, "reason": "refused"})
        return s, None

    def _action(self, data: dict, login: str | None) -> Response:
        action = data.get("action")
        s, err = self._session_for(data, login, str(action)[:20])
        if err is not None:
            return err
        assert s is not None
        if action not in ACTIONS:
            return _json(400, {"ok": False, "reason": "unknown action"})
        if s.mode != "takeover":  # watch is view only, enforced here, not by hiding buttons
            self._refused(s, action, "watch mode")
            return _json(403, {"ok": False, "reason": "view only"})
        init = data["init_data"]
        if action in ("back", "reload"):
            r = self._verify(s.token, init, "check", login)
            if not r.get("ok"):
                self._refused(s, action, str(r.get("reason") or "refused")[:100])
                return _json(403, {"ok": False, "reason": "refused"})
            try:
                self.ops.back() if action == "back" else self.ops.reload()
                self._touch()
            except Exception as e:  # noqa: BLE001
                return _json(200, {"ok": False, "reason": f"{action} failed: {type(e).__name__}"})
            self._audit("browser.viewer", "ok", what=action, grant_id=s.grant_id)
            return _json(200, {"ok": True})
        if action == "extend":
            r = self._verify(s.token, init, "extend", login)
            if not r.get("ok"):
                self._refused(s, action, str(r.get("reason") or "refused")[:100])
                return _json(403, {"ok": False, "reason": str(r.get("reason") or "refused")[:100]})
            s.expires, s.extended = self._expiry(r), True
            self._cache.clear()  # cached checks carry the old expiry
            return _json(200, {"ok": True, "left": s.left(self.clock()), "can_extend": False})
        # hand back (design 7.4): the detector re-runs; the coordinator closes the grant (single use)
        try:
            state = self.ops.human_state()
        except Exception:  # noqa: BLE001 - the hand back still goes through
            state = "page now: unknown, human check gone: unknown"
        r = self._verify(s.token, init, "hand_back", login, state)
        if not r.get("ok"):
            self._refused(s, action, str(r.get("reason") or "refused")[:100])
            return _json(403, {"ok": False, "reason": str(r.get("reason") or "refused")[:100]})
        self._audit("browser.viewer", "handed_back", grant_id=s.grant_id)
        self._end(s, "handed back", CLOSE_HANDED_BACK)
        self._cache.clear()
        return _json(200, {"ok": True, "closed": True})

    def _touch(self) -> None:
        """His input in a takeover counts as activity for the host's idle timer."""
        try:
            self.host.last_op = self.host.clock()
        except Exception:  # noqa: BLE001
            pass

    # -- websocket --

    def ws_auth(self, ws: WSConn, msg: dict, login: str | None) -> Session | None:
        if not isinstance(msg, dict) or msg.get("type") != "auth":
            self._refused(None, "ws", "no auth message")
            return None
        s, err = self._session_for(msg, login, "ws")
        if err is not None or s is None:
            return None
        r = self._verify(s.token, msg["init_data"], "check", login)
        if not r.get("ok"):
            self._refused(s, "ws", str(r.get("reason") or "refused")[:100])
            return None
        s.expires = min(s.expires, self._expiry(r))
        s.init_data = str(msg["init_data"])
        s.rechecked = self.clock()
        # at most one viewer socket per host: a new open replaces every other one
        for o in list(self.sessions.values()):
            if o.ws is not None and o is not s:
                o.ws.close(CLOSE_REPLACED, "replaced")
                o.ws = None
        if s.ws is not None:
            s.ws.close(CLOSE_REPLACED, "replaced")
        s.ws = ws
        return s

    def ws_message(self, s: Session, msg) -> None:
        """One message from the page. Watch: everything is dropped and audited (server side)."""
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind not in INPUT_TYPES and kind not in ACTIONS:
            return
        if s.mode != "takeover":
            self._refused(s, str(kind), "watch mode")
            return
        if kind in ACTIONS:  # actions go over HTTP with fresh initData, never over the socket
            self._refused(s, str(kind), "action over the socket")
            return
        try:
            if kind == "tap":
                self.ops.tap(_unit(msg.get("x")), _unit(msg.get("y")))
            elif kind == "drag":
                self.ops.drag(
                    (_unit(msg.get("x0")), _unit(msg.get("y0"))), (_unit(msg.get("x1")), _unit(msg.get("y1")))
                )
            elif kind == "scroll":
                dy = _num(msg.get("dy"))
                self.ops.scroll(
                    max(-SCROLL_MAX, min(SCROLL_MAX, dy)), _unit(msg.get("x", 0.5)), _unit(msg.get("y", 0.5))
                )
            elif kind == "text":
                t = msg.get("text")
                if isinstance(t, str) and t:
                    self.ops.text(t[:TEXT_MAX])
            elif kind == "key":
                if msg.get("key") in KEYS:
                    self.ops.key(msg["key"])
            self._touch()
        except Exception as e:  # noqa: BLE001 - one failed input never ends the session
            log.info("viewer input %s failed: %s", kind, type(e).__name__)

    def ws_due(self, s: Session) -> tuple[int, str] | None:
        """Why the socket must close now, or None."""
        if self.host.closed is not None or self.stop.is_set():
            return CLOSE_BROWSER, "browser closed"
        if s.closed:
            return CLOSE_HANDED_BACK if s.closed == "handed back" else CLOSE_REFUSED, s.closed
        if self.clock() >= s.expires:
            return CLOSE_EXPIRED, "session expired"
        now = self.clock()
        if s.init_data and now - s.rechecked >= RECHECK_S:
            # review r1 should-fix 10: the grant may have closed (Skip, Stop, the Ask expired)
            s.rechecked = now
            try:
                r = self.client.verify(
                    {
                        **self._who(),
                        "token": s.token,
                        "init_data": s.init_data,
                        "action": "check",
                        "tailnet_login": s.login,
                    }
                )
            except Exception:  # noqa: BLE001 - cannot confirm the grant: close (fail closed)
                r = {"ok": False, "reason": "grant check failed"}
            if not r.get("ok"):
                s.closed = str(r.get("reason") or "grant closed")[:100]
                return CLOSE_REFUSED, s.closed
        return None

    def serve_ws(self, conn, headers: dict) -> None:
        """After the 101 answer. Auth first (5 s), then frames out and input in until closed."""
        ws = WSConn(conn)
        login, why = self._login(headers)
        if why:
            self._refused(None, "ws", why)
            ws.close(CLOSE_REFUSED, "refused")
            return
        conn.settimeout(WS_AUTH_S)
        try:
            op, data = ws_recv(conn)
            msg = json.loads(data) if op == 0x1 else None
        except (OSError, WSClosed, ValueError):
            ws.close(CLOSE_REFUSED, "refused")
            return
        s = self.ws_auth(ws, msg, login)
        if s is None:
            ws.close(CLOSE_REFUSED, "refused")
            return
        try:
            ws.send_json({"type": "ready", "mode": s.mode, "left": s.left(self.clock())})
        except (OSError, WSClosed):
            return
        pump = threading.Thread(target=self.frames, args=(s, ws), daemon=True, name="viewer-frames")
        pump.start()
        conn.settimeout(READ_S)  # a started frame gets the full read time; idle waits use select
        try:
            while True:
                due = self.ws_due(s)
                if due:
                    if s.closed and s.ws is not ws:
                        break
                    ws.close(*due)
                    if due[0] == CLOSE_EXPIRED:
                        self._audit("browser.viewer", "expired", grant_id=s.grant_id)
                        self._end(s, "session expired", CLOSE_EXPIRED)
                    break
                if s.ws is not ws:  # replaced by a newer socket
                    break
                try:
                    ready, _, _ = select.select([conn], [], [], 0.5)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                try:
                    op, data = ws_recv(conn)
                except (OSError, WSClosed):
                    break
                if op == 0x8:
                    break
                if op == 0x9:
                    ws.send(0xA, data)
                    continue
                if op != 0x1:
                    continue
                try:
                    self.ws_message(s, json.loads(data))
                except ValueError:
                    continue
        finally:
            ws.close(1000, "")
            if s.ws is ws:
                s.ws = None

    def frames(self, s: Session, ws: WSConn) -> None:
        """JPEG frames (at most 8 a second) and a state line each second, only while the socket is
        open and the memory gate has not shed the screencast. Frames are never written anywhere."""
        last_state = 0.0
        while s.ws is ws and not ws.closed and not self.stop.is_set() and self.host.closed is None:
            t0 = time.monotonic()
            if self.paused:
                time.sleep(0.5)
                continue
            try:
                jpeg = self.ops.capture()
                if jpeg:
                    ws.send(0x2, jpeg)
                if t0 - last_state >= 1.0:
                    st = self.ops.state()
                    ws.send_json({"type": "state", **st, "left": s.left(self.clock())})
                    last_state = t0
            except (OSError, WSClosed):
                return
            except Exception as e:  # noqa: BLE001 - a busy main thread or a page in navigation
                log.debug("frame skipped: %s", type(e).__name__)
                time.sleep(0.5)
            dt = time.monotonic() - t0
            if dt < 1.0 / FPS:
                time.sleep(1.0 / FPS - dt)

    # -- the socket server --

    def serve_forever(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return  # the host closed the socket: we are done
            if not self._conns.acquire(blocking=False):
                _send_response(conn, _json(503, {"ok": False, "reason": "busy"}))
                conn.close()
                continue
            threading.Thread(target=self._conn, args=(conn,), daemon=True, name="viewer-conn").start()

    def _conn(self, conn) -> None:
        try:
            conn.settimeout(READ_S)
            req = read_request(conn)
            if req is None:
                _send_response(conn, _json(400, {"ok": False}))
                return
            method, path, headers, body = req
            if method == "GET" and path.split("?", 1)[0] == "/browser/api/ws":
                key = headers.get("sec-websocket-key", "")
                if headers.get("upgrade", "").lower() != "websocket" or not key or self.host.closed:
                    _send_response(conn, _json(400, {"ok": False}))
                    return
                accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode()
                )
                self.serve_ws(conn, headers)
                return
            _send_response(conn, self.handle_http(method, path, headers, body))
        except OSError:
            pass
        except Exception as e:  # noqa: BLE001 - one bad connection never stops the viewer
            log.warning("viewer connection failed: %s", type(e).__name__)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            self._conns.release()

    # -- the [Watch] card (design 7.5) --

    def request_watch_card(self, poll_s: float = 2.0, give_up_s: float = 600.0) -> None:
        """Once the agent's page has a public http(s) site, ask the coordinator for the watch
        grant and its card (the coordinator decides: setting, private chat, port). Once per host."""
        spec = self.host.spec
        if spec.throwaway or spec.task_id is None:
            return
        https = (self.host.ports or {}).get("https")
        t0 = time.monotonic()
        while not self.stop.is_set() and self.host.closed is None and time.monotonic() - t0 < give_up_s:
            try:
                url = self.ops.run(lambda: self.host.driver.page.url if self.host.driver.page else "")
            except Exception:  # noqa: BLE001
                url = ""
            site = A.site(url) if str(url).startswith(("http://", "https://")) else ""
            if site:
                r = self.client.grant(
                    {
                        "mode": "watch",
                        **self._who(),
                        "caller": spec.caller or "browser",
                        "site": site,
                        "session_id": self.host.session_id,
                        "https_port": https,
                    }
                )
                self._audit(
                    "browser.watch_card", "requested" if r.get("ok") else "failed", card=r.get("card")
                )
                return
            self.stop.wait(poll_s)


def _unit(v) -> float:
    x = _num(v)
    return max(0.0, min(1.0, x))


def _num(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x and abs(x) != float("inf") else 0.0


def read_request(conn) -> tuple[str, str, dict, bytes] | None:
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > REQ_MAX:
            return None
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    try:
        lines = head.decode("latin-1").split("\r\n")
        method, path, _ver = lines[0].split(" ", 2)
    except ValueError:
        return None
    headers: dict[str, str] = {}
    for ln in lines[1:]:
        k, sep, v = ln.partition(":")
        if sep:
            headers[k.strip().lower()] = v.strip()
    try:
        n = int(headers.get("content-length") or 0)
    except ValueError:
        return None
    if n < 0 or n > BODY_MAX:
        return None
    body = rest
    while len(body) < n:
        chunk = conn.recv(min(65536, n - len(body)))
        if not chunk:
            return None
        body += chunk
    return method, path, headers, body[:n]


_REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 503: "Service Unavailable"}


def _send_response(conn, r: Response) -> None:
    head = [f"HTTP/1.1 {r.status} {_REASONS.get(r.status, 'Error')}", f"Content-Type: {r.ctype}"]
    head += [f"Content-Length: {len(r.body)}", "Connection: close", "Cache-Control: no-store"]
    head += [f"{k}: {v}" for k, v in r.headers.items() if k.lower() != "cache-control"]
    try:
        conn.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + r.body)
    except OSError:
        pass


def attach(host, sock) -> Viewer:
    """B1's hook: serve the viewer on the bound 127.0.0.1 backend socket for this host's life."""
    v = Viewer(host, sock)
    host.memory_hooks.append(v.shed)
    _VIEWERS[:] = [v]
    threading.Thread(target=v.serve_forever, daemon=True, name="viewer-http").start()
    threading.Thread(target=v.request_watch_card, daemon=True, name="viewer-watch-card").start()
    return v
