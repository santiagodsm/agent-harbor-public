"""Read the worker's coordinator bearer token from the login Keychain (never printed, never logged).

The owner stores it once per worker with the commands scripts/install-mini.sh prints, which feed
`add-generic-password -U -a $USER -s agent-harbor-worker-token -w <token>` to `security -i` on
stdin, so the token never appears in any process's argv.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

from agent_harbor.config import parse_env_file

SECURITY = "/usr/bin/security"
log = logging.getLogger("agent_harbor.worker.keychain")


class TokenUnavailable(RuntimeError):
    pass


def read_token(service: str = "agent-harbor-worker-token") -> str:
    proc = subprocess.run(
        [SECURITY, "find-generic-password", "-s", service, "-w"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        raise TokenUnavailable(
            f"Keychain item '{service}' not found or not readable (exit {proc.returncode})"
        )
    return token


# ---- review fix wave B (finding 8): secrets.env fallback for catalog tool secrets ---------------
#
# On the mini the installer writes Keychain items over SSH, where the login Keychain is often
# locked, so `harbor-files-token-agents` can be missing while `~/agent-harbor/config/secrets.env`
# already holds the same token (the same fallback harbor-files itself uses: files/callers.py).
# Only the items listed here have a fallback; the file is used only when it is a regular file (not
# a symlink) owned by this user with no group/other bits; only the one key asked for is kept in
# memory; values are never logged.

SECRETS_FALLBACK_KEYS = {"harbor-files-token-agents": "HARBOR_FILES_TOKEN_AGENTS"}
DEFAULT_SECRETS_ENV = Path.home() / "agent-harbor" / "config" / "secrets.env"


def secrets_env_token(service: str, path: Path = DEFAULT_SECRETS_ENV, key: str | None = None) -> str | None:
    key = key or SECRETS_FALLBACK_KEYS.get(service)
    if key is None:
        return None
    path = Path(path)
    try:
        st = os.lstat(path)
    except OSError:
        return None  # no file: no fallback
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        log.warning("%s is not a 0600 regular file owned by this user: token fallback ignored", path)
        return None
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        log.warning("could not read %s for the token fallback", path)
        return None
    value = parse_env_file(text).get(key) or None  # only this key survives the call
    del text
    return value


def read_token_with_fallback(
    secrets_path: Path = DEFAULT_SECRETS_ENV, keychain: Callable[[str], str] = read_token
) -> Callable[[str], str]:
    """A catalog SecretReader: the Keychain item first, then (for SECRETS_FALLBACK_KEYS only) the
    matching secrets.env key. Raises TokenUnavailable when neither has it (the entry is dropped)."""

    def read(service: str) -> str:
        try:
            tok = keychain(service)
        except Exception:  # noqa: BLE001 - any Keychain failure means "try the fallback"
            tok = ""
        if tok:
            return tok
        tok = secrets_env_token(service, secrets_path)
        if tok:
            log.info("catalog secret %s read from the secrets.env fallback", service)  # name only
            return tok
        raise TokenUnavailable(f"Keychain item '{service}' not found and no secrets.env fallback")

    return read


# ---- task 0130 (WP1): the chat lane's coordinator token ------------------------------------------
# install-mini.sh generates COORDINATOR_API_TOKEN_MINI_CHAT in secrets.env (source of truth, like the
# harbor-files tokens) and tries to copy it to the login Keychain item agent-harbor-chat-token
# (`security -i`, token on stdin). Over SSH that copy can fail (locked Keychain), so the chat lane
# reads the Keychain first and then that one secrets.env key (same file checks as above). Kept out
# of SECRETS_FALLBACK_KEYS: no catalog tool can ask for a worker token.
LANE_TOKEN_KEYS = {"agent-harbor-chat-token": "COORDINATOR_API_TOKEN_MINI_CHAT"}


def read_lane_token(
    service: str, secrets_path: Path = DEFAULT_SECRETS_ENV, keychain: Callable[[str], str] = read_token
) -> str:
    key = LANE_TOKEN_KEYS.get(service)
    if key is None:
        raise TokenUnavailable(f"'{service}' is not a lane token item")
    try:
        tok = keychain(service)
    except Exception:  # noqa: BLE001 - any Keychain failure means "try secrets.env"
        tok = ""
    if tok:
        return tok
    tok = secrets_env_token(service, secrets_path, key=key)
    if tok:
        log.info("lane token %s read from the secrets.env fallback", service)  # name only
        return tok
    raise TokenUnavailable(f"Keychain item '{service}' not found and no {key} in secrets.env")
