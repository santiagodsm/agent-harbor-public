"""Per-person Chromium profiles (the design notes; decision 1; task 0107 B1).

A profile is Chromium's user data dir (cookies, local storage, the logins he did in a takeover).
Location: the internal disk, `<home>/data/browser/profiles/<key>/`, 0700, never HomeData, never
backed up. Key: the person for private scopes (`personal`, `personal:<person>`), `family-shared`
for every `family:*` scope (a family group never loads a private profile). Any other scope gets
no profile (the tool is enabled only for personal and family scopes).

Throwaway mode (the unsubscribe fallback, N0 contract `open(..., throwaway=True)`): a fresh
profile under `<home>/data/browser/throwaway/`, no logins, downloads blocked, deleted when the
host closes; the reaper deletes any left behind by a crash.

After each run the caches are deleted (expected under 100 MB per profile; over 300 MB is a
warning line in the health output).
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

from agent_harbor.browser import paths

PERSON_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
FAMILY_SHARED = "family-shared"
THROWAWAY_PREFIX = "throwaway:"
WARN_MB = 300
CACHE_DIRS = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "ShaderCache",
    "GrShaderCache",
    "GraphiteDawnCache",
    "Service Worker/CacheStorage",
    "Service Worker/ScriptCache",
)


def profile_key(person: str, scope: str) -> str:
    """ValueError when there is no profile for this person and scope."""
    s = (scope or "").strip()
    if s.startswith("family:"):
        return FAMILY_SHARED
    if s == "personal" or s.startswith("personal:"):
        p = (person or "").strip()
        if not PERSON_RE.fullmatch(p):
            raise ValueError(f"no browser profile: bad person {person!r}")
        if s.startswith("personal:") and s.split(":", 1)[1] != p:
            raise ValueError(f"no browser profile: {p} is not the person of {s}")
        return p
    raise ValueError(f"no browser profile for scope {s!r}")


def profile_dir(home: Path, key: str) -> Path:
    if key != FAMILY_SHARED and not PERSON_RE.fullmatch(key):
        raise ValueError(f"bad profile key {key!r}")
    return paths.private_dir(paths.profiles_dir(home) / key)


def new_throwaway(home: Path) -> tuple[str, Path]:
    base = paths.private_dir(paths.throwaway_dir(home))
    d = Path(tempfile.mkdtemp(prefix="t", dir=str(base)))
    os.chmod(d, 0o700)
    return THROWAWAY_PREFIX + d.name, d


def is_throwaway_dir(home: Path, d: Path) -> bool:
    try:
        return Path(d).resolve().parent == paths.throwaway_dir(home).resolve()
    except OSError:
        return False


def remove_throwaway(home: Path, d: Path) -> bool:
    """Delete one throwaway profile (only ever a direct child of the throwaway dir)."""
    if not is_throwaway_dir(home, d):
        return False
    shutil.rmtree(d, ignore_errors=True)
    return not Path(d).exists()


def clean_caches(d: Path) -> int:
    """Delete the cache folders (top level and Default/). Returns how many were removed."""
    n = 0
    for root in (Path(d), Path(d) / "Default"):
        for c in CACHE_DIRS:
            p = root / c
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
                n += 1
    return n


def size_mb(d: Path) -> float:
    total = 0
    for dirpath, _dirs, files in os.walk(d):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total / 1024 / 1024
