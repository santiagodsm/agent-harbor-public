"""The worker's local journal (~/agent-system/journal.sqlite), written BEFORE anything is reported.

One row per execution the worker leased: lease, attempt, fencing token, PID, checkpoints, outcome
and output. States move leased -> running -> finished -> reported. An entry not yet `reported` is
replayed to the coordinator on (re)start or reconnect before the worker takes a new lease, so a
result produced while the coordinator was unreachable is delivered once, and an interrupted run is
never silently forgotten (ARCHITECTURE.md §6, "Offline and reconnection").
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS entry (
    execution_id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL,
    fencing_token INTEGER NOT NULL,
    attempt INTEGER,
    kind TEXT,
    lease TEXT NOT NULL,                  -- the lease as received (JSON)
    state TEXT NOT NULL CHECK (state IN ('leased', 'running', 'finished', 'reported')),
    pid INTEGER,
    outcome TEXT,                         -- the completion report, JSON, written before sending it
    ack TEXT,                             -- coordinator's answer: completed | accepted | duplicate | ...
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoint (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id INTEGER NOT NULL REFERENCES entry (execution_id),
    ts TEXT NOT NULL,
    name TEXT NOT NULL,
    detail TEXT
);
"""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Journal:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")  # an outcome on disk survives a power cut
        self.conn.executescript(SCHEMA)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _exec(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            self.conn.execute(sql, params)

    def record_lease(self, lease: dict) -> None:
        now = _now()
        self._exec(
            "INSERT OR IGNORE INTO entry (execution_id, task_id, fencing_token, attempt, kind, lease, state,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?, 'leased', ?, ?)",
            (
                lease["execution_id"],
                lease["task_id"],
                lease["fencing_token"],
                lease.get("attempt"),
                lease.get("kind"),
                json.dumps(lease, sort_keys=True),
                now,
                now,
            ),
        )

    def mark_running(self, execution_id: int) -> None:
        """Called once the coordinator confirmed the lease, before any side effect starts."""
        self._exec(
            "UPDATE entry SET state='running', updated_at=? WHERE execution_id=? AND state='leased'",
            (_now(), execution_id),
        )
        self.checkpoint(execution_id, "started")

    def set_pid(self, execution_id: int, pid: int) -> None:
        self._exec("UPDATE entry SET pid=?, updated_at=? WHERE execution_id=?", (pid, _now(), execution_id))

    def checkpoint(self, execution_id: int, name: str, detail: str | None = None) -> None:
        self._exec(
            "INSERT INTO checkpoint (execution_id, ts, name, detail) VALUES (?,?,?,?)",
            (execution_id, _now(), name[:100], (detail or None) and detail[:500]),
        )

    def record_outcome(self, execution_id: int, report: dict) -> None:
        self._exec(
            "UPDATE entry SET state='finished', outcome=?, updated_at=?"
            " WHERE execution_id=? AND state!='reported'",
            (json.dumps(report, sort_keys=True), _now(), execution_id),
        )

    def mark_reported(self, execution_id: int, ack: str) -> None:
        self._exec(
            "UPDATE entry SET state='reported', ack=?, updated_at=? WHERE execution_id=?",
            (ack[:100], _now(), execution_id),
        )

    def entry(self, execution_id: int) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute("SELECT * FROM entry WHERE execution_id=?", (execution_id,)).fetchone()

    def checkpoints(self, execution_id: int) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT ts, name, detail FROM checkpoint WHERE execution_id=? ORDER BY id", (execution_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def pending(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self.conn.execute("SELECT * FROM entry WHERE state!='reported' ORDER BY execution_id")
            )

    def replay_entries(self) -> list[dict]:
        """The unreported entries in the coordinator's /v1/journal/replay shape."""
        out = []
        for r in self.pending():
            out.append(
                {
                    "execution_id": r["execution_id"],
                    "task_id": r["task_id"],
                    "fencing_token": r["fencing_token"],
                    "attempt": r["attempt"],
                    "state": r["state"],
                    "pid": r["pid"],
                    "pid_alive": pid_alive(r["pid"]) if r["state"] == "running" else False,
                    "checkpoints": self.checkpoints(r["execution_id"])[-50:],
                    "outcome": json.loads(r["outcome"]) if r["outcome"] else None,
                }
            )
        return out
