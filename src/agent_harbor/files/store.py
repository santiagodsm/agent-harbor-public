"""`files.sqlite`: connection, transactions and its own numbered migrations.

Single writer (the harbor-files process). WAL, foreign keys on. Migrations live in
`agent_harbor/files/migrations/NNNN_name.sql`, numbered from 0001 without gaps, each applied
atomically and recorded in `schema_migration` (same contract as agent.sqlite's runner).
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

from agent_harbor.db.repository import Clock, iso, utcnow

_MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


def migration_files() -> list[tuple[int, str, str]]:
    root = resources.files("agent_harbor.files") / "migrations"
    out = []
    for entry in root.iterdir():
        m = _MIGRATION_RE.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.name, entry.read_text()))
    out.sort()
    versions = [v for v, _, _ in out]
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"files migrations must be numbered 0001.. without gaps, found {versions}")
    return out


class FilesDB:
    def __init__(self, path: Path | str, clock: Clock = utcnow):
        self.path = str(path)
        self.clock = clock
        self._lock = threading.RLock()
        self._depth = 0
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA synchronous=NORMAL")

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def now(self) -> str:
        return iso(self.clock())

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT under the process lock; re-entrant on the same thread."""
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield self.conn
                finally:
                    self._depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self.conn
            except BaseException:
                self._depth = 0
                self.conn.execute("ROLLBACK")
                raise
            else:
                self._depth = 0
                self.conn.execute("COMMIT")

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.conn.execute(sql, params))

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def migrate(self) -> list[int]:
        """Apply pending migrations, each atomically. Returns the versions applied."""
        applied: list[int] = []
        with self._lock:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migration ("
                " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            done = {r[0] for r in self.conn.execute("SELECT version FROM schema_migration")}
            for version, name, sql in migration_files():
                if version in done:
                    continue
                script = (
                    "BEGIN IMMEDIATE;\n%s\n;INSERT INTO schema_migration (version, name, applied_at)"
                    " VALUES (%d, '%s', '%s');" % (sql, version, name, self.now())
                )
                try:
                    self.conn.executescript(script)
                    bad = self.conn.execute("PRAGMA foreign_key_check").fetchall()
                    if bad:
                        raise RuntimeError(f"files migration {name} breaks foreign keys: {bad[:3]}")
                    self.conn.execute("COMMIT")
                except BaseException:
                    if self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                    raise
                applied.append(version)
        return applied

    def schema_version(self) -> int:
        row = self.one("SELECT MAX(version) AS v FROM schema_migration")
        return int(row["v"] or 0) if row else 0
