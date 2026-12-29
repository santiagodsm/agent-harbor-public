"""Only send the bearer token to the coordinator over the real Tailscale path.

The MacBook worker talks plain HTTP to http://100.64.0.10:8740. 100.64.0.0/10 is CGNAT space:
on a hotel or carrier network with Tailscale down, that address can be a stranger's host, and
the token would go to it in clear. Before EVERY request the guard checks that
  1. `route -n get <ip>` sends the packet through a utun interface (the Tailscale tunnel), and
  2. the Tailscale CLI reports BackendState Running and a peer whose MagicDNS name is
     mac-mini, that holds exactly <ip>, and is Online.
If anything is off, the request is not made and the coordinator counts as offline.
(Later option: HTTPS via `tailscale serve`; see the design notes.)

WP4 (night 2026-10-26): this guard protects the Tailscale path only. The MacBook worker now tries
the mini's LAN address first (worker/endpoints.py: home-subnet check plus a proof that the server
holds the worker's token) and uses this guard only when it falls back to Tailscale, so Tailscale
no longer has to be up while the LAN works. `for_url` still decides which coordinator_url
(loopback or the Tailscale address) is acceptable as the fallback.
"""

from __future__ import annotations

import ipaddress
import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agent_harbor import tailscale_cli
from agent_harbor.config import TAILSCALE_IP, TAILSCALE_PEER, ConfigError

ROUTE = "/sbin/route"
TAILSCALE_CLIS = tailscale_cli.CANDIDATES  # one list for the repo (task 0121)
CGNAT = ipaddress.ip_network("100.64.0.0/10")

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


class CoordinatorPathUntrusted(httpx.ConnectError):
    """Raised instead of sending a request when the path to the coordinator is not Tailscale."""


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess:
    # TAILSCALE_BE_CLI=1 for the app binary under launchd (also set in the worker plist)
    env = tailscale_cli.env() if argv and tailscale_cli.is_tailscale(argv[0]) else None
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=10, check=False, env=env)


class TailscaleGuard:
    def __init__(
        self,
        ip: str = TAILSCALE_IP,
        peer: str = TAILSCALE_PEER,
        run: Runner = _run,
        cli: str | None = None,
    ):
        self.ip, self.peer, self.run = ip, peer.lower(), run
        self.cli = cli or next((c for c in TAILSCALE_CLIS if Path(c).exists()), None)

    @classmethod
    def for_url(cls, url: str, **kw) -> TailscaleGuard | None:
        """None for a loopback coordinator (the mini's own worker). A guard for the mini's
        Tailscale address. Anything else over plain HTTP is a configuration error."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            addr = None
        if addr is not None and addr.is_loopback:
            return None
        if parts.scheme == "http" and host == TAILSCALE_IP:
            return cls(ip=host, **kw)
        if parts.scheme == "http" and addr is not None and addr in CGNAT:
            raise ConfigError(f"coordinator {host} is not the mini's Tailscale address {TAILSCALE_IP}")
        raise ConfigError(
            f"refusing coordinator URL {url!r}: plain HTTP is only allowed to 127.0.0.1 or {TAILSCALE_IP}"
        )

    def problem(self) -> str | None:
        """None if the path is the Tailscale tunnel to the mini, else the reason it is not."""
        try:
            r = self.run([ROUTE, "-n", "get", self.ip])
        except (OSError, subprocess.SubprocessError) as e:
            return f"route lookup failed: {type(e).__name__}"
        iface = None
        for line in (r.stdout or "").splitlines():
            key, _, val = line.strip().partition(":")
            if key == "interface":
                iface = val.strip()
        if r.returncode != 0 or not iface or not iface.startswith("utun"):
            return f"route to {self.ip} is via {iface or 'nothing'}, not a Tailscale utun interface"
        if self.cli is None:
            return "Tailscale CLI not found"
        try:
            r = self.run([self.cli, "status", "--json"])
            status = json.loads(r.stdout or "")
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            return f"tailscale status failed: {type(e).__name__}"
        if r.returncode != 0 or not isinstance(status, dict) or status.get("BackendState") != "Running":
            return "Tailscale is not running"
        for peer in (status.get("Peer") or {}).values():
            if not isinstance(peer, dict) or self.ip not in (peer.get("TailscaleIPs") or []):
                continue
            name = str(peer.get("DNSName") or "").split(".", 1)[0].lower()
            if name != self.peer:
                return f"{self.ip} belongs to Tailscale peer {name!r}, not {self.peer!r}"
            if peer.get("Online") is not True:
                return f"Tailscale peer {self.peer} is offline"
            return None
        return f"no Tailscale peer holds {self.ip}"

    def require(self) -> None:
        reason = self.problem()
        if reason is not None:
            raise CoordinatorPathUntrusted(f"not sending the worker token: {reason}")
