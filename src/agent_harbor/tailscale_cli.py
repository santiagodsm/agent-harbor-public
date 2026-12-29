"""Where the Tailscale CLI is, and how to run it outside a terminal (task 0121).

One list for the whole repo (the worker's route guard and the browser port check). Absolute paths
only: launchd and non-interactive SSH shells have no `/opt/homebrew/bin` or `/usr/local/bin` on
PATH, so `tailscale` by name is never used.

`TAILSCALE_BE_CLI=1`: under launchd the Tailscale.app binary otherwise tries to start the GUI and
exits with "The Tailscale GUI failed to start" (2026-10-25 MacBook install finding; 2026-10-30 the
mini worker's browser port check). Tailscale's own `tailscale` wrapper script sets the same value.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
CANDIDATES = (
    APP_CLI,  # standalone / App Store app (both Macs)
    "/usr/local/bin/tailscale",  # the app's "install CLI" wrapper
    "/opt/homebrew/bin/tailscale",  # Homebrew open-source build
)


def resolve(
    candidates: Iterable[str] = CANDIDATES, exists: Callable[[str], bool] = os.path.exists
) -> str | None:
    """The first candidate that exists, else None."""
    for c in candidates:
        if exists(c):
            return c
    return None


def is_tailscale(argv0: str) -> bool:
    return Path(str(argv0)).name.lower() == "tailscale"


KEEP = ("PATH", "HOME")  # review r2b minor (B1): nothing else of the worker's environment (tokens)


def env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Only PATH and HOME from `base` (default os.environ), plus TAILSCALE_BE_CLI=1. The worker's
    other variables (tokens, tickets) never reach the Tailscale binary."""
    src = os.environ if base is None else base
    e = {k: src[k] for k in KEEP if src.get(k)}
    e["TAILSCALE_BE_CLI"] = "1"
    return e
