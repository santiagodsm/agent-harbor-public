"""Which coordinator address the worker uses (WP4): LAN first, Tailscale as the fallback.

Order on every selection:
  1. LAN: resolve `mac-mini.local` (Bonjour) with a short timeout, keep only addresses in
     the configured home LAN subnet(s), then ask that address for a proof that it holds this
     worker's token (GET /proof, HMAC over a fresh random nonce; agent_harbor.netpolicy). Only
     then is the bearer token sent there. On a foreign network a host answering the .local name
     cannot produce the proof, so the token never leaves on that path.
  2. Tailscale: the existing TailscaleGuard checks (utun route, peer name, online) before every
     request, exactly as before.

The working choice is remembered. While on Tailscale the LAN path is retried every `retry_s`;
while on the LAN the proof is renewed every `retry_s` (the LAN address may change via DHCP). Any
transport error resets the choice, so the next request selects again (LAN first).
The worker no longer needs Tailscale up when the LAN works.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import logging
import secrets
import socket
import time
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

from agent_harbor.netpolicy import SourceAllowlist, proof_ok, token_kid
from agent_harbor.worker.tailscale_guard import CoordinatorPathUntrusted, TailscaleGuard

log = logging.getLogger("agent_harbor.worker.endpoints")

Resolver = Callable[[str], list[str]]
ProofGetter = Callable[[str, dict, float], httpx.Response]


def resolve_ipv4(host: str, timeout: float) -> list[str]:
    """IPv4 addresses for `host`, or [] if resolution fails or takes longer than `timeout`
    (Bonjour lookups of an absent host can hang for seconds; the thread is abandoned)."""
    try:
        return [str(ipaddress.IPv4Address(host))]
    except ValueError:
        pass
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(socket.getaddrinfo, host, None, socket.AF_INET, socket.SOCK_STREAM)
        infos = fut.result(timeout=timeout)
    except (concurrent.futures.TimeoutError, OSError):
        return []
    finally:
        pool.shutdown(wait=False)
    out: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in out:
            out.append(ip)
    return out


def _get(url: str, params: dict, timeout: float) -> httpx.Response:
    # a bare request: no Authorization header, no redirects
    return httpx.get(url, params=params, timeout=timeout, follow_redirects=False)


class CoordinatorEndpoints:
    def __init__(
        self,
        tailscale_url: str,
        lan_url: str,
        token: str,
        lan_subnets: tuple[str, ...],
        *,
        guard: TailscaleGuard | None,
        probe_timeout_s: float = 2.0,
        retry_s: float = 300.0,
        resolve: Callable[[str, float], list[str]] = resolve_ipv4,
        get: ProofGetter = _get,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.tailscale_url = tailscale_url.rstrip("/")
        self.lan_url = lan_url.rstrip("/")
        self._token = token
        self.lan_nets = SourceAllowlist(lan_subnets)
        self.guard = guard
        self.probe_timeout_s = probe_timeout_s
        self.retry_s = retry_s
        self.resolve, self.get, self.clock = resolve, get, clock
        self.mode: str | None = None  # "lan" | "tailscale" | None (select on next request)
        self.lan_base: str | None = None
        self._next_lan_try = 0.0
        self._lan_verified_at = 0.0
        if self.lan_url:
            parts = urlsplit(self.lan_url)
            if parts.scheme != "http" or not parts.hostname:
                raise ValueError(f"LAN coordinator URL must be http://<host>:<port>, got {lan_url!r}")
            self._lan_host, self._lan_port = parts.hostname, parts.port or 80

    def base_url(self) -> str:
        """The base URL for the next request. Raises CoordinatorPathUntrusted if neither path can
        be trusted right now (the daemon treats that as 'coordinator offline')."""
        now = self.clock()
        if self.mode == "lan" and now - self._lan_verified_at < self.retry_s:
            return self.lan_base  # type: ignore[return-value]
        if self.lan_url and (self.mode == "lan" or now >= self._next_lan_try):
            base = self.probe_lan()
            if base is not None:
                if self.mode != "lan" or base != self.lan_base:
                    log.info("coordinator path: LAN %s", base)
                self.mode, self.lan_base, self._lan_verified_at = "lan", base, now
                return base
            self._next_lan_try = now + self.retry_s
        if self.guard is not None:
            try:
                self.guard.require()
            except CoordinatorPathUntrusted:
                self.mode = None
                raise
        if self.mode != "tailscale":
            log.info("coordinator path: Tailscale %s", self.tailscale_url)
        self.mode, self.lan_base = "tailscale", None
        return self.tailscale_url

    def failed(self) -> None:
        """A request on the current path failed at the transport level: select again next time,
        LAN first (cheap: a short probe)."""
        if self.mode is not None:
            log.info("coordinator path %s failed; selecting again", self.mode)
        self.mode, self.lan_base = None, None
        self._next_lan_try = 0.0

    def probe_lan(self) -> str | None:
        if not self.lan_url:
            return None
        for ip in self.resolve(self._lan_host, self.probe_timeout_s):
            if not self.lan_nets.allows(ip):
                log.info(
                    "LAN name %s resolved to %s, outside the home LAN subnet; skipped", self._lan_host, ip
                )
                continue
            base = f"http://{ip}:{self._lan_port}"
            nonce = secrets.token_hex(16)
            try:
                r = self.get(
                    base + "/proof", {"kid": token_kid(self._token), "nonce": nonce}, self.probe_timeout_s
                )
            except httpx.HTTPError:
                continue
            if r.status_code == 200:
                try:
                    presented = r.json().get("proof")
                except ValueError:
                    presented = None
                if proof_ok(self._token, nonce, presented):
                    return base
            log.warning("LAN host %s did not prove it is the coordinator; token not sent there", ip)
        return None
