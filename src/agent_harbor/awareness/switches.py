"""Kill switches for the awareness features (task 0077; handoff 2026-10-28 section 10).

File: `~/agent-harbor/config/awareness.json` (the app home's config dir; HARBOR_AWARENESS_SWITCHES
or HARBOR_HOME override it), a JSON object such as {"summaries": false}.

- The coordinator creates the file at startup, before its first tick, when it is missing
  (`ensure_file`: 0600, O_EXCL, never overwrites) with the eight FAIL_CLOSED keys set to false.
- A key set to `false` (the JSON literal) turns that feature off; a key left out or set to
  anything else leaves it on.
- Read with an mtime cache: every call does one stat; the file is re-read only when its mtime,
  size or inode changed, so an edit takes effect within one tick of whoever asks.
- Missing (also after a failed creation), unreadable (bad JSON, not an object, permission, too
  big) or a symlink: the FAIL_CLOSED keys are OFF, `brief`, `summaries` and `consolidate` stay on;
  one WARNING log line per change of the file, never an exception (review round 1, finding 3).

Task 0099 (N0 of the 2026-10-29 night) adds NIGHT_0099: replan, job_repair, mail_actions,
messages_watch, messages_send, browser, school, travel, subscriptions, action_tracker, weather.
They are not FAIL_CLOSED (everything ships on; the file the coordinator creates does not list
them).

Every package honours its key: `if not switches.enabled("summaries"): ...`. Two keys restore old
behaviour when false: `summaries` brings back the 07:30 matters digest, `attention_delivery`
restores direct sending by producers.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

log = logging.getLogger("agent_harbor.awareness.switches")

KEYS = (
    "brief",
    "memory_backfill",
    "learn",
    "consolidate",
    "attention_delivery",
    "summaries",
    "calendar_watch",
    "reminders_watch",
    "data_map",
    "trackers",
    "list_routing",
    # task 0099 (N0, the 2026-10-29 night): one key per package. Missing = on, `false` = off within
    # one tick; NOT fail closed (an unreadable or symlinked file leaves them on, with the log
    # line). The outside-reaching ones have a second, hard off in engine-connectors.json
    # (mail_actions, messages_read, messages_send, browser) and their approvals.
    "replan",
    "job_repair",
    "mail_actions",
    "messages_watch",
    "messages_send",
    "browser",
    "school",
    "travel",
    "subscriptions",
    "action_tracker",
    "weather",
    # task 0120 (S1b): school events written to the family calendar (missing = on, like the rest)
    "school_calendar",
    # tasks 0130-0137 (night 2026-11-15, CHAT_EXPERIENCE_DESIGN 8.2): all eleven keys added once
    # here by WP1 so the packages do not collide on this tuple. Missing = on; not fail closed.
    "chat_lane",
    "chat_prompt_v2",
    "topic_timeline",
    "card_binding",
    "quiet_system",
    "stream_replies",
    "fast_path",
    "usage_page",
    "photo_chat",
    "whisper_active_hours",
    "voice_replies",
    # task 0140 (WP9): the Family Folder bridge (missing = on; dry run unless config says live)
    "family_folder",
    # task 0141 (2026-11-16): Shelly fixes her own mess (auto-merge duplicates, past items close,
    # incidents handed to her, stale inbox files filed, spam outcome lines). Missing = on.
    "self_tidy",
)
NIGHT_0099 = KEYS[KEYS.index("replan") : KEYS.index("school_calendar") + 1]
# task 0130: the 2026-11-15 night's keys (CHAT_EXPERIENCE_DESIGN 8.2). Kept out of NIGHT_0099 so the
# legacy suites also get them off via tests/conftest.py (task 0138); production default stays on.
NIGHT_1115 = KEYS[KEYS.index("chat_lane") : KEYS.index("family_folder") + 1]
# review round 1 (finding 3): these reach outside (sending, reading his accounts, writing memory
# from others' text) and fail closed: off when the file is missing or cannot be read
FAIL_CLOSED = (
    "attention_delivery",
    "calendar_watch",
    "reminders_watch",
    "learn",
    "memory_backfill",
    "data_map",
    "list_routing",
    "trackers",
)
FILE_NAME = "awareness.json"
MAX_BYTES = 16 * 1024
ENV_PATH = "HARBOR_AWARENESS_SWITCHES"


def default_path(env=None) -> Path:
    env = os.environ if env is None else env
    if env.get(ENV_PATH):
        return Path(env[ENV_PATH])
    home = Path(env["HARBOR_HOME"]) if env.get("HARBOR_HOME") else Path.home() / "agent-harbor"
    return home / "config" / FILE_NAME


def ensure_file(path: Path | str | None = None) -> bool:
    """Coordinator startup: create the switch file when missing (0600, O_EXCL: never overwrites a
    file or follows a symlink) with every FAIL_CLOSED key false. True when it was created. Never
    raises: a failure is logged and the readers fail closed on the missing file."""
    p = Path(path) if path is not None else default().path
    body = json.dumps({k: False for k in FAIL_CLOSED}, indent=1, sort_keys=True) + "\n"
    try:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        return False
    except OSError as e:
        log.warning("awareness switches: %s not created (%s); %s stay off", p, e, ", ".join(FAIL_CLOSED))
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
    except OSError as e:
        log.warning("awareness switches: %s not written (%s)", p, e)
        return False
    log.info("awareness switches: created %s (%s off)", p, ", ".join(FAIL_CLOSED))
    return True


_CLOSED = frozenset(FAIL_CLOSED)
_OFF_LIST = ", ".join(FAIL_CLOSED)


class Switches:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else default_path()
        self._sig: tuple | None = None  # (mtime_ns, size, ino) of the last read, or ("missing",)
        self._off: frozenset[str] = frozenset()
        self._warned: tuple | None = None

    def _warn(self, sig: tuple, msg: str, *args) -> None:
        if self._warned != sig:  # one line per change of the file, not one per tick
            self._warned = sig
            log.warning("awareness switches: " + msg, *args)

    def _refresh(self) -> None:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            sig = ("missing",)
            self._sig, self._off = sig, _CLOSED
            self._warn(sig, "%s missing; %s off", self.path, _OFF_LIST)
            return
        except OSError as e:
            sig = ("error", str(e))
            self._sig, self._off = sig, _CLOSED
            self._warn(sig, "%s unreadable (%s); %s off", self.path, e, _OFF_LIST)
            return
        sig = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode)
        if sig == self._sig:
            return
        self._sig = sig
        self._off = _CLOSED  # fail closed until the file is read and parsed
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            self._warn(sig, "%s is a symlink or not a regular file; %s off", self.path, _OFF_LIST)
            return
        if st.st_size > MAX_BYTES:
            self._warn(sig, "%s is larger than %d bytes; %s off", self.path, MAX_BYTES, _OFF_LIST)
            return
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as f:
                data = json.loads(f.read(MAX_BYTES + 1) or b"null")
        except (OSError, ValueError) as e:
            self._warn(sig, "%s unreadable (%s); %s off", self.path, type(e).__name__, _OFF_LIST)
            return
        if not isinstance(data, dict):
            self._warn(sig, "%s is not a JSON object; %s off", self.path, _OFF_LIST)
            return
        unknown = sorted(k for k in data if k not in KEYS)
        if unknown:
            self._warn(sig, "%s has unknown keys %s (ignored)", self.path, unknown[:5])
        self._off = frozenset(k for k, v in data.items() if k in KEYS and v is False)
        if self._off:
            log.info("awareness switches: off = %s", sorted(self._off))

    def enabled(self, key: str) -> bool:
        """False when the file sets this key to false, or (a FAIL_CLOSED key) when the file is
        missing or unreadable; True otherwise. Raises KeyError for an unknown key (a
        typo in code must fail in tests, not silently stay on)."""
        if key not in KEYS:
            raise KeyError(key)
        self._refresh()
        return key not in self._off

    def states(self) -> dict[str, bool]:
        self._refresh()
        return {k: k not in self._off for k in KEYS}


_DEFAULT: Switches | None = None


def default() -> Switches:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Switches()
    return _DEFAULT


def set_path(path: Path | str | None) -> Switches:
    """Point the process-wide switches at another file (tests, the status CLI). None = default."""
    global _DEFAULT
    _DEFAULT = Switches(path)
    return _DEFAULT


def enabled(key: str) -> bool:
    return default().enabled(key)


def states() -> dict[str, bool]:
    return default().states()
