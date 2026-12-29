"""Network admission shared by the coordinator API and the worker (WP4, night 2026-10-26).

Two pieces, both pure (no subprocess, no network):

1. `SourceAllowlist`: the coordinator binds 0.0.0.0 so it is reachable on the LAN (whose address
   DHCP may change), on Tailscale and on loopback. Every request is admitted only if its TCP peer
   address is in loopback, the home LAN subnet(s) or the tailnet range; the worker token is then
   checked as before. This is an application check, not a firewall: nothing on the system changes.

2. The coordinator proof: before the worker sends its bearer token over plain HTTP on a LAN (where
   `mac-mini.local` could be answered by any host on a foreign network), it asks the
   server to prove it holds the same token: GET /proof?kid=<key id>&nonce=<random> must return
   HMAC-SHA256(token, "agent-harbor-coordinator-proof:" + nonce). A stranger cannot compute that,
   so the token is never sent to it. The key id is a short hash of the token, which reveals nothing
   usable about it.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from collections.abc import Iterable

PROOF_CONTEXT = b"agent-harbor-coordinator-proof:"


class SourceAllowlist:
    def __init__(self, networks: Iterable[str]):
        self.networks = tuple(ipaddress.ip_network(n, strict=False) for n in networks)
        if not self.networks:
            raise ValueError("an empty allowlist would admit nobody; refusing to start that way")

    def allows(self, host: str | None) -> bool:
        """True only for a literal IP address inside one of the networks. Anything else (a name,
        None, an unparsable value) is refused: fail closed."""
        if not host:
            return False
        try:
            addr = ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped  # ::ffff:192.168.4.10 counts as the IPv4 address
        return any(addr.version == n.version and addr in n for n in self.networks)

    def __repr__(self) -> str:
        return f"SourceAllowlist({', '.join(map(str, self.networks))})"


def token_kid(token: str) -> str:
    """Key id the worker sends with a proof request: 16 hex chars of SHA-256 of its token."""
    return hashlib.sha256(b"agent-harbor-kid:" + token.encode()).hexdigest()[:16]


def coordinator_proof(token: str, nonce: str) -> str:
    return hmac.new(token.encode(), PROOF_CONTEXT + nonce.encode(), hashlib.sha256).hexdigest()


def proof_ok(token: str, nonce: str, presented: str | None) -> bool:
    if not presented:
        return False
    return hmac.compare_digest(coordinator_proof(token, nonce).encode(), presented.encode())
