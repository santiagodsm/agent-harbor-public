#!/usr/bin/python3
"""Shared helpers for the harbor gateway programs (stdlib only, Python 3.9 compatible).

Imported by harbor-shell, hooks/update, hooks/post-receive and harbor-backup-serve via
sys.path manipulation (they live next to this file or one directory below).
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import sqlite3
import sys

DEFAULT_REPOS_DIR = "/Users/harbor/repos"
DEFAULT_DATA_DIR = "/Users/harbor/agent-system/data"
DEFAULT_LOG_DIR = "/Users/harbor/agent-system/logs"
DEFAULT_CONFIG_DIR = "/Users/harbor/agent-system/config"

# Repository names are ASCII lowercase only. APFS is case-insensitive, so `SANDBOX` would open
# sandbox.git while every DB key (branch_owner.repo, change_request.repo) would differ; callers
# must also resolve the name with canonical_repo(), which requires an exact directory entry.
REPO_RE = re.compile(r"^[a-z0-9._-]+$")
# Worker branches are ASCII lowercase only for the same reason: refs/heads/task/7-X and
# refs/heads/task/7-x are different names to git and to the DB but the same loose ref file.
WORKER_REF_RE = re.compile(r"^refs/heads/(task|review)/[a-z0-9][a-z0-9._/-]*$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS push_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    repo TEXT,
    agent TEXT,
    via_ssh INTEGER NOT NULL DEFAULT 0,
    ref TEXT,
    old_sha TEXT,
    new_sha TEXT,
    decision TEXT NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS branch_owner (
    repo TEXT NOT NULL,
    ref TEXT NOT NULL,
    agent TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo, ref)
);
"""


def env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value else default


def repos_dir() -> str:
    return env("HARBOR_REPOS_DIR", DEFAULT_REPOS_DIR)


def data_dir() -> str:
    return env("HARBOR_DATA_DIR", DEFAULT_DATA_DIR)


def log_dir() -> str:
    return env("HARBOR_LOG_DIR", DEFAULT_LOG_DIR)


def config_dir() -> str:
    return env("HARBOR_CONFIG_DIR", DEFAULT_CONFIG_DIR)


def canonical_repo(name: str, base: str = None):
    """Return `name` if <base>/<name>.git is an exact (case-sensitive) directory entry of a real
    directory, else None. Never trusts the filesystem's case folding."""
    if not name or not REPO_RE.match(name) or name in (".", "..") or name.startswith("."):
        return None
    base = base or repos_dir()
    try:
        entries = os.listdir(base)
    except OSError:
        return None
    entry = name + ".git"
    if entry not in entries:
        return None
    path = os.path.join(base, entry)
    if os.path.islink(path) or not os.path.isdir(path):
        return None
    return name


def repo_of_git_dir(git_dir: str):
    """Canonical repo name of a bare repo directory (exact entry in its parent), or None."""
    real = os.path.realpath(git_dir)
    base = os.path.basename(real)
    if not base.endswith(".git"):
        return None
    return canonical_repo(base[:-4], os.path.dirname(real))


def worker_ref_ok(ref: str) -> bool:
    """True if ref is an acceptable worker branch name (task/* or review/*, lowercase ASCII)."""
    if not WORKER_REF_RE.match(ref or ""):
        return False
    if ".." in ref or "//" in ref or ref.endswith("/") or ref.endswith("."):
        return False
    return not any(c.endswith(".lock") or c.startswith(".") for c in ref.split("/"))


# pushover.env (<config>/pushover.env, harbor-owned 0600). The names are the mini's convention
# (~/monitoring/.pushover): PUSHOVER_APP_TOKEN / PUSHOVER_USER_KEY. The older names
# PUSHOVER_TOKEN / PUSHOVER_USER (post-receive before task 0011) are still accepted.
PUSHOVER_TOKEN_KEYS = ("PUSHOVER_APP_TOKEN", "PUSHOVER_TOKEN")
PUSHOVER_USER_KEYS = ("PUSHOVER_USER_KEY", "PUSHOVER_USER")


def pushover_credentials(text: str):
    """(token, user) from pushover.env text; either is "" when absent. Never logs a value."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    token = next((values[k] for k in PUSHOVER_TOKEN_KEYS if values.get(k)), "")
    user = next((values[k] for k in PUSHOVER_USER_KEYS if values.get(k)), "")
    return token, user


def now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def open_db() -> sqlite3.Connection:
    """Open (creating if needed) gateway.sqlite in the data dir, WAL mode, schema applied."""
    directory = data_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, "gateway.sqlite")
    conn = sqlite3.connect(path, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    return conn


def audit(
    decision: str,
    reason: str,
    repo: str = None,
    agent: str = None,
    via_ssh: bool = False,
    ref: str = None,
    old_sha: str = None,
    new_sha: str = None,
    conn: sqlite3.Connection = None,
) -> None:
    """Write one audit row. Never raises: auditing must not turn a deny into a crash
    (a failure to audit is itself reported on stderr)."""
    own = conn is None
    try:
        if own:
            conn = open_db()
        conn.execute(
            "INSERT INTO push_audit (ts, repo, agent, via_ssh, ref, old_sha, new_sha, decision,"
            " reason) VALUES (?,?,?,?,?,?,?,?,?)",
            (now(), repo, agent, 1 if via_ssh else 0, ref, old_sha, new_sha, decision, reason),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - last resort reporting
        sys.stderr.write("harbor: audit write failed: %s\n" % exc)
    finally:
        if own and conn is not None:
            conn.close()


def deny(message: str) -> None:
    sys.stderr.write("harbor: denied: %s\n" % message)
    sys.exit(1)
