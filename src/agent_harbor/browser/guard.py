"""What the browser may open and do (the design notes, 8; task 0107 B1).

URL guard (SSRF, design 3): only `http`/`https`, no `user:password@`, no `localhost`, and every
address the name resolves to must be public (no loopback, LAN, link-local, tailnet/CGNAT,
multicast, reserved); the same rule as the engine's web fetcher (`worker/engine_web._public`).
Name resolution runs in a daemon thread with a hard timeout. Inside the page, a route rule aborts
sub-requests to non-public IP literals and `localhost` (a DNS name that later resolves to a private
address is not re-checked per request: that limit is accepted, the page runs without his logins
unless he took over).

Action gate (design 8): B2 (0110) owns the full purchase / settings / send gate with approval
grants in `agent_harbor.browser.gates` (`check(person, scope, task_id, op, target, page) -> str |
None`). Until that module exists the host uses `default_gate` here, which FAILS CLOSED: any
target matching the design's word list (English and Spanish) or a page with card fields is
refused with "needs approval" and the exact action text, and there is no way to approve it yet.
Typing into a password or one-time-code field is always refused (B1, `typing_refused`).
"""

from __future__ import annotations

import importlib
import ipaddress
import re
import socket
import threading
from collections.abc import Callable
from urllib.parse import urlsplit

RESOLVE_TIMEOUT_S = 5.0
GATES_MODULE = "agent_harbor.browser.gates"  # B2's hook (absent until B2 ships)

SPEND_WORDS = (
    "pay",
    "pay now",
    "buy",
    "buy now",
    "place order",
    "place your order",
    "checkout",
    "check out",
    "book",
    "book now",
    "reserve",
    "subscribe",
    "confirm purchase",
    "complete purchase",
    "start trial",
    "start free trial",
    "donate",
    "purchase",
    "pagar",
    "comprar",
    "comprar ahora",
    "realizar pedido",
    "hacer pedido",
    "finalizar compra",
    "reservar",
    "suscribir",
    "suscribirse",
    "suscríbete",
    "confirmar compra",
    "prueba gratis",
    "iniciar prueba",
    "donar",
)
SETTINGS_WORDS = (
    "settings",
    "account settings",
    "change password",
    "password",
    "delete account",
    "close account",
    "configuración",
    "ajustes",
    "contraseña",
    "cambiar contraseña",
    "eliminar cuenta",
    "borrar cuenta",
)
SEND_WORDS = ("send", "submit message", "post", "publish", "enviar", "publicar", "enviar mensaje")
_WORDS = re.compile(
    r"(?<![\w])("
    + "|".join(re.escape(w) for w in sorted(SPEND_WORDS + SETTINGS_WORDS + SEND_WORDS, key=len, reverse=True))
    + r")(?![\w])",
    re.IGNORECASE,
)
SECRET_AUTOCOMPLETE = ("current-password", "new-password", "one-time-code")


def public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return not (
        a.is_private
        or a.is_loopback
        or a.is_link_local
        or a.is_multicast
        or a.is_reserved
        or a.is_unspecified
        or (isinstance(a, ipaddress.IPv4Address) and a in ipaddress.ip_network("100.64.0.0/10"))
    )


def _resolve(host: str, timeout: float, resolver) -> list[str] | None:
    box: dict = {}

    def work():
        try:
            box["r"] = [ai[4][0] for ai in resolver(host, None, 0, socket.SOCK_STREAM)]
        except OSError:
            box["r"] = []

    t = threading.Thread(target=work, daemon=True, name="browser-resolve")
    t.start()
    t.join(timeout)
    return box.get("r") if not t.is_alive() else None


def check_url(url: str, *, resolver=socket.getaddrinfo, timeout: float = RESOLVE_TIMEOUT_S) -> str | None:
    """None when the URL may be opened, else the reason."""
    try:
        p = urlsplit(str(url or "").strip())
        _ = p.port
    except ValueError:
        return "not a valid address"
    if p.scheme not in ("http", "https"):
        return "only http(s) addresses"
    if not p.hostname:
        return "the address has no host"
    if p.username is not None or p.password is not None:
        return "addresses with a user name or password are refused"
    host = p.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".ts.net")):
        return "local, LAN or tailnet addresses are refused"
    try:
        ipaddress.ip_address(host)
        return None if public_ip(host) else "private or local addresses are refused"
    except ValueError:
        pass
    addrs = _resolve(host, timeout, resolver)
    if addrs is None:
        return "the name did not resolve in time"
    if not addrs:
        return "the name does not resolve"
    if not all(public_ip(a) for a in addrs):
        return "the name points to a private or local address"
    return None


def subrequest_allowed(url: str) -> bool:
    """The in-page route rule: http(s)/data/blob only; IP literals must be public; no localhost."""
    try:
        p = urlsplit(url)
    except ValueError:
        return False
    if p.scheme in ("data", "blob", "about"):
        return True
    if p.scheme not in ("http", "https", "ws", "wss") or not p.hostname:
        return False
    host = p.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return public_ip(host)


def typing_refused(target: dict) -> bool:
    t = str(target.get("type") or "").lower()
    ac = str(target.get("autocomplete") or "").lower()
    return t == "password" or any(a in ac for a in SECRET_AUTOCOMPLETE)


def action_text(op: str, target: dict, page: dict) -> str:
    """The exact action text an approval would bind to (B2 uses the same shape)."""
    name = str(target.get("name") or target.get("text") or "").strip()[:120]
    where = page.get("site_path") or ""
    total = page.get("total")
    s = f'browser {op} "{name}" on {where}'
    return s + (f", total shown: {total}" if total else "")


def default_gate(
    person: str, scope: str, task_id, op: str, target: dict, page: dict, grant=None
) -> str | None:
    """B1's fail-closed stand-in for B2's gate: the action text when the action needs approval."""
    words = " ".join(str(target.get(k) or "") for k in ("name", "text", "value_label", "form_action", "href"))
    if _WORDS.search(words) or page.get("card_fields"):
        return action_text(op, target, page)
    return None


def gate_fn() -> Callable:
    """B2's `gates.check` when that module exists, else `default_gate`."""
    try:
        mod = importlib.import_module(GATES_MODULE)
    except ModuleNotFoundError as e:
        if e.name != GATES_MODULE:
            raise
        return default_gate
    fn = getattr(mod, "check", None)
    return fn if callable(fn) else default_gate
