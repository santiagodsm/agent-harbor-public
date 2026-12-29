"""Caller registry and per-caller scopes (FP section 3.3).

A caller is a bot or agent that hands files to the pipeline. Each has a name, the Keychain item
name of its API token (the token is never stored in files.sqlite; when the Keychain copy is
missing the service falls back to the same token in secrets.env, see `keychain_then_secrets`),
the scope patterns it may use and a default scope. Every operation checks that the file's scope
is allowed for the caller; a file in another scope is reported as "not found", so its existence does not leak.

Identity: on the localhost API the bearer token is the identity (never a name in the body). On
the spool, the directory `<spool>/files-in/<caller>/` is the identity and the JSON `caller` field
must match it (all writers run as miniowner; this is the same trust level as the incident spool).
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import stat
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.config import parse_env_file
from agent_harbor.files.paths import BadPath, scope_allowed, validate_scope, validate_scope_pattern
from agent_harbor.files.store import FilesDB

log = logging.getLogger("agent_harbor.files.callers")

CALLER_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
KEYCHAIN_RE = re.compile(r"^[a-z][a-z0-9-]{2,80}$")
SECURITY = "/usr/bin/security"
MIN_TOKEN_LEN = 32


class CallerError(PermissionError):
    """Unknown or disabled caller, or a scope the caller may not use."""


@dataclass(frozen=True)
class Caller:
    name: str
    token_keychain: str
    allowed_scopes: tuple[str, ...]
    default_scope: str
    enabled: bool

    def allows(self, scope: str) -> bool:
        return scope_allowed(scope, self.allowed_scopes)


def _row_to_caller(r) -> Caller:
    return Caller(
        name=r["name"],
        token_keychain=r["token_keychain"],
        allowed_scopes=tuple(json.loads(r["allowed_scopes"])),
        default_scope=r["default_scope"],
        enabled=bool(r["enabled"]),
    )


def register(
    db: FilesDB, name: str, token_keychain: str, scopes: list[str], default_scope: str, enabled: bool = True
) -> Caller:
    """Create or update a caller. Validates every field; idempotent."""
    if not CALLER_RE.match(name or ""):
        raise CallerError(f"invalid caller name {name!r}")
    if not KEYCHAIN_RE.match(token_keychain or ""):
        raise CallerError(f"invalid Keychain item name {token_keychain!r}")
    try:
        pats = [validate_scope_pattern(p) for p in scopes]
        validate_scope(default_scope)
    except BadPath as e:
        raise CallerError(str(e)) from e
    if not pats:
        raise CallerError("a caller needs at least one scope")
    if not scope_allowed(default_scope, pats):
        raise CallerError(f"default scope {default_scope} is not among the allowed scopes")
    now = db.now()
    with db.tx() as c:
        c.execute(
            "INSERT INTO caller (name, token_keychain, allowed_scopes, default_scope, enabled,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET"
            " token_keychain=excluded.token_keychain,"
            " allowed_scopes=excluded.allowed_scopes, default_scope=excluded.default_scope,"
            " enabled=excluded.enabled, updated_at=excluded.updated_at",
            (name, token_keychain, json.dumps(pats), default_scope, int(enabled), now, now),
        )
    return _row_to_caller(db.one("SELECT * FROM caller WHERE name = ?", (name,)))


def get(db: FilesDB, name: str) -> Caller:
    """The enabled caller `name`; CallerError otherwise (fail closed)."""
    r = db.one("SELECT * FROM caller WHERE name = ?", (name,))
    if r is None:
        raise CallerError(f"unknown caller {name!r}")
    caller = _row_to_caller(r)
    if not caller.enabled:
        raise CallerError(f"caller {name!r} is disabled")
    return caller


def enabled_callers(db: FilesDB) -> list[Caller]:
    return [_row_to_caller(r) for r in db.query("SELECT * FROM caller WHERE enabled = 1 ORDER BY name")]


def check_scope(caller: Caller, scope: str) -> str:
    try:
        validate_scope(scope)
    except BadPath as e:
        raise CallerError(str(e)) from e
    if not caller.allows(scope):
        raise CallerError(f"caller {caller.name} may not use scope {scope}")
    return scope


# ---- tokens --------------------------------------------------------------------------------

TokenSource = Callable[[str], "str | None"]


def keychain_token(item: str, timeout: float = 10.0) -> str | None:
    """Read a generic password from the login Keychain by service name. Never logged.

    Returns None when the item is missing or the Keychain does not answer (fail closed)."""
    if not KEYCHAIN_RE.match(item or ""):
        return None
    try:
        proc = subprocess.run(
            [SECURITY, "find-generic-password", "-s", item, "-w"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        log.warning("Keychain did not return the token item %s", item)
        return None
    tok = proc.stdout.strip() if proc.returncode == 0 else ""
    return tok or None


# Keychain item -> the secrets.env key that holds the same token (the installer's source of truth,
# scripts/install-mini.sh FILES_TOKEN_KEYS/FILES_TOKEN_ITEMS). Only these items have a fallback.
SECRETS_FALLBACK_KEYS = {
    "harbor-files-token-pilot": "HARBOR_FILES_TOKEN",
    "harbor-files-token-agents": "HARBOR_FILES_TOKEN_AGENTS",
}


class SecretsEnvTokens:
    """Reads a caller token from `<home>/config/secrets.env` (fix h, 2026-10-27).

    Why: the installer writes the Keychain copy over SSH, where the login Keychain is often locked,
    so the copy can be missing while secrets.env (0600, same user) already holds the token.

    Safety: the file is used only if it is a regular file (not a symlink), owned by this user and
    has no group/other permission bits (the same rule as `config.read_secrets_env`); otherwise it is
    ignored with a warning (fail closed: the caller is refused). The parsed file is cached keyed on
    (mtime_ns, size, inode), so an edit or an atomic replace (the installer's mktemp + mv) is
    picked up on the next lookup without a restart. Values are never logged."""

    def __init__(self, path: Path, keys: dict[str, str] | None = None):
        self.path = Path(path)
        self.keys = dict(SECRETS_FALLBACK_KEYS if keys is None else keys)
        self._sig: tuple[int, int, int] | None = None
        self._values: dict[str, str] = {}
        self._lock = threading.Lock()
        self._warned: tuple[int, int, int] | None = None

    def _load(self) -> dict[str, str]:
        try:
            st = os.lstat(self.path)
        except OSError:
            return {}  # no file: no fallback
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        unsafe = (
            not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077
        )
        with self._lock:
            if unsafe:
                if self._warned != sig:  # warn once per file version, not per request
                    self._warned = sig
                    log.warning(
                        "%s is not a 0600 regular file owned by this user: token fallback ignored", self.path
                    )
                return {}
            if sig == self._sig:
                return self._values
        try:
            parsed = parse_env_file(self.path.read_text())
        except (OSError, UnicodeDecodeError):
            log.warning("could not read %s for the token fallback", self.path)
            return {}
        # review fix wave B (7b): keep only the token keys this fallback serves; every other secret
        # in the file (Telegram token, backup passphrase, ...) is dropped right away, never cached
        wanted = set(self.keys.values())
        values = {k: v for k, v in parsed.items() if k in wanted}
        del parsed
        with self._lock:
            self._sig, self._values = sig, values
        return values

    def __call__(self, item: str) -> str | None:
        key = self.keys.get(item)
        if key is None:
            return None
        return self._load().get(key) or None


def keychain_then_secrets(secrets_path: Path, keychain: TokenSource = keychain_token) -> TokenSource:
    """The service's token source: the Keychain item first (preferred when present), else the
    matching secrets.env key. Missing in both = None = the caller is refused (fail closed)."""
    fallback = SecretsEnvTokens(secrets_path)

    def source(item: str) -> str | None:
        tok = keychain(item)
        if tok and len(tok) >= MIN_TOKEN_LEN:
            return tok
        tok = fallback(item)
        if tok:
            log.info("caller token item %s read from the secrets.env fallback", item)  # name only
        return tok

    return source


class TokenRegistry:
    """Maps a presented bearer token to its caller. Tokens are read from the source (the service
    uses `keychain_then_secrets`) once per caller and cached in memory; comparison is constant
    time; short tokens are refused."""

    def __init__(self, db: FilesDB, source: TokenSource = keychain_token):
        self.db = db
        self.source = source
        self._cache: dict[str, str] = {}
        self._lock = threading.Lock()

    def _token_for(self, caller: Caller) -> str | None:
        with self._lock:
            if caller.name in self._cache:
                return self._cache[caller.name]
        tok = self.source(caller.token_keychain)
        if not tok or len(tok) < MIN_TOKEN_LEN:
            return None  # not cached: a later Keychain fix is picked up without a restart
        with self._lock:
            self._cache[caller.name] = tok
        return tok

    def identify(self, presented: str | None) -> Caller | None:
        if not presented or len(presented) < MIN_TOKEN_LEN:
            return None
        found = None
        for caller in enabled_callers(self.db):
            tok = self._token_for(caller)
            # compare against every caller (no early exit) to keep timing flat
            if tok and hmac.compare_digest(tok.encode(), presented.encode()):
                found = caller
        return found
