"""The small job table: `data/transcribe.sqlite` on the internal disk (single writer: the service).

Statuses: queued -> waiting (guards closed) -> running -> done | failed.
After a crash or restart, `waiting`/`running` jobs go back to `queued`; a job interrupted twice
while running is failed ("interrupted twice") so a file that kills the service cannot loop.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS job (
  id          TEXT PRIMARY KEY,
  audio       TEXT NOT NULL,
  out_dir     TEXT NOT NULL,
  stem        TEXT NOT NULL,
  language    TEXT,
  model       TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('queued','waiting','running','done','failed')),
  reason      TEXT,
  attempts    INTEGER NOT NULL DEFAULT 0,
  created_at  REAL NOT NULL,
  started_at  REAL,
  finished_at REAL,
  audio_s     REAL,
  peak_mb     INTEGER,
  outputs     TEXT
);
CREATE INDEX IF NOT EXISTS job_status ON job(status, created_at);
"""
ACTIVE = ("queued", "waiting", "running")
FIELDS = ("reason", "attempts", "started_at", "finished_at", "audio_s", "peak_mb", "outputs")


class JobStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def close(self) -> None:
        with self._lock:
            self.db.close()

    @staticmethod
    def _row(r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        d["outputs"] = json.loads(d["outputs"]) if d.get("outputs") else None
        return d

    def add(
        self, job_id: str, audio: str, out_dir: str, stem: str, language: str | None, model: str
    ) -> tuple[dict, bool]:
        """Insert a queued job; an existing id returns the existing row (idempotent), created=False."""
        with self._lock:
            r = self.db.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
            if r is not None:
                return self._row(r), False  # type: ignore[return-value]
            self.db.execute(
                "INSERT INTO job (id, audio, out_dir, stem, language, model, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)",
                (job_id, audio, out_dir, stem, language, model, time.time()),
            )
            return self._row(self.db.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()), True  # type: ignore[return-value]

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            return self._row(self.db.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone())

    def next_queued(self) -> dict | None:
        with self._lock:
            return self._row(
                self.db.execute(
                    "SELECT * FROM job WHERE status = 'queued' ORDER BY created_at, rowid LIMIT 1"
                ).fetchone()
            )

    def set(self, job_id: str, status: str, **fields) -> None:
        bad = set(fields) - set(FIELDS)
        if bad:
            raise ValueError(f"unknown job fields {bad}")
        if "outputs" in fields and fields["outputs"] is not None:
            fields["outputs"] = json.dumps(fields["outputs"])
        cols = ", ".join(["status = ?"] + [f"{k} = ?" for k in fields])
        with self._lock:
            self.db.execute(f"UPDATE job SET {cols} WHERE id = ?", (status, *fields.values(), job_id))

    def active_count(self) -> int:
        with self._lock:
            return int(
                self.db.execute(
                    "SELECT COUNT(*) FROM job WHERE status IN ('queued','waiting','running')"
                ).fetchone()[0]
            )

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM job GROUP BY status")}

    def recover(self) -> list[str]:
        """At start: put interrupted jobs back in the queue; fail those interrupted twice."""
        failed = []
        with self._lock:
            for r in self.db.execute(
                "SELECT id, status, attempts FROM job WHERE status IN ('waiting','running')"
            ).fetchall():
                if r["status"] == "running" and r["attempts"] >= 2:
                    self.db.execute(
                        "UPDATE job SET status='failed', reason=?, finished_at=? WHERE id=?",
                        ("interrupted twice while running (service restarted)", time.time(), r["id"]),
                    )
                    failed.append(r["id"])
                else:
                    self.db.execute("UPDATE job SET status='queued' WHERE id=?", (r["id"],))
        return failed

    def prune(self, keep_days: int) -> int:
        cut = time.time() - keep_days * 86400
        with self._lock:
            return self.db.execute(
                "DELETE FROM job WHERE status IN ('done','failed') AND finished_at < ?", (cut,)
            ).rowcount
