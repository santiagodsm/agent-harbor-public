"""Browser audit (the design notes; task 0107 B1).

Rows go to `audit_event` (operation browser.*) and one `browser_session` row per host run in
`agent.sqlite` on the internal disk, written by the host with a short busy timeout. When the
database is missing or busy the event goes to `<home>/run/browser/audit.jsonl` (0600) instead;
auditing never blocks or breaks a browser op.

What is never recorded: typed text, query strings, fragments, user info, keystrokes, cookies.
`browser.navigate` keeps scheme, host and path; `browser.action` keeps op, element role and
accessible name and the text LENGTH. `clean_meta` drops any key that could carry typed content.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("agent_harbor.browser.audit")

FORBIDDEN_KEYS = frozenset(
    {"text", "value", "typed", "keys", "keystrokes", "query", "password", "cookie", "fragment", "url"}
)
DB_TIMEOUT_S = 3.0


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def safe_url(url: str) -> str:
    """scheme://host[:port]/path, nothing else (no query, fragment or user info)."""
    try:
        p = urlsplit(str(url or ""))
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
    except ValueError:
        return ""
    if not p.scheme:
        return ""
    return f"{p.scheme}://{host}{port}{p.path or '/'}"


def site(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def clean_meta(meta: dict) -> dict:
    out = {}
    for k, v in (meta or {}).items():
        if k.lower() in FORBIDDEN_KEYS:
            continue
        if isinstance(v, str) and len(v) > 300:
            v = v[:300]
        out[k] = v
    return out


class Audit:
    def __init__(
        self, home: Path, *, actor: str, person: str, scope: str, task_id, db_path: Path | None = None
    ):
        from agent_harbor.browser import paths

        self.home = Path(home)
        self.actor = actor or "browser"
        self.person, self.scope, self.task_id = person, scope, task_id
        self.db_path = Path(db_path) if db_path else paths.db_file(self.home)
        self.spool = paths.run_dir(self.home) / "audit.jsonl"

    def _db(self) -> sqlite3.Connection | None:
        if not self.db_path.is_file():
            return None
        c = sqlite3.connect(str(self.db_path), timeout=DB_TIMEOUT_S)
        c.execute(f"PRAGMA busy_timeout={int(DB_TIMEOUT_S * 1000)}")
        return c

    def _spool(self, row: dict) -> None:
        try:
            self.spool.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.spool, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, sort_keys=True) + "\n")
        except OSError as e:
            log.warning("browser audit spool not written: %s", e)

    def event(self, operation: str, result: str = "ok", **meta) -> None:
        md = clean_meta({"person": self.person, "scope": self.scope, "task_id": self.task_id, **meta})
        row = {
            "ts": now_iso(),
            "actor": self.actor,
            "operation": operation,
            "result": result,
            "entity": f"task:{self.task_id}" if self.task_id is not None else None,
            "metadata": md,
        }
        try:
            c = self._db()
            if c is not None:
                with c:
                    c.execute(
                        "INSERT INTO audit_event (ts, actor, operation, entity, result, metadata)"
                        " VALUES (?,?,?,?,?,?)",
                        (
                            row["ts"],
                            row["actor"],
                            operation,
                            row["entity"],
                            result,
                            json.dumps(md, sort_keys=True),
                        ),
                    )
                c.close()
                return
        except sqlite3.Error as e:
            log.warning("browser audit to the database failed (%s); spooled", e)
        self._spool(row)

    def session_start(
        self,
        *,
        owner: str,
        profile_key: str,
        throwaway: bool,
        ports: dict,
        rss_kb: int | None,
        deadline_at: str,
    ) -> int | None:
        try:
            c = self._db()
            if c is None:
                return None
            with c:
                cur = c.execute(
                    "INSERT INTO browser_session (caller, scope, owner, person, task_id, profile_key,"
                    " throwaway,"
                    " ports, rss_kb_launch, deadline_at, started_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self.actor,
                        self.scope,
                        owner or self.person,
                        self.person,
                        self.task_id,
                        profile_key,
                        1 if throwaway else 0,
                        json.dumps(ports, sort_keys=True),
                        rss_kb,
                        deadline_at,
                        now_iso(),
                    ),
                )
                sid = int(cur.lastrowid)
            c.close()
            return sid
        except sqlite3.Error as e:
            log.warning("browser_session row not written: %s", e)
            return None

    def session_close(self, session_id: int | None, reason: str, rss_peak_kb: int | None) -> None:
        if session_id is None:
            return
        try:
            c = self._db()
            if c is None:
                return
            with c:
                c.execute(
                    "UPDATE browser_session SET closed_at=?, close_reason=?, rss_kb_peak=? WHERE session_id=?"
                    " AND closed_at IS NULL",
                    (now_iso(), reason, rss_peak_kb, session_id),
                )
            c.close()
        except sqlite3.Error as e:
            log.warning("browser_session %s not closed in the database: %s", session_id, e)
