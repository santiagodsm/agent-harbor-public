"""Operator commands for the calendar watcher, the reminders observer and the daily calendar
classification (task 0084 A8). Run on the mini as miniowner after the deploy that brings
migration 0032:

    ~/agent-harbor/venv/bin/python -m agent_harbor.awareness.calendar_admin status
    ~/agent-harbor/venv/bin/python -m agent_harbor.awareness.calendar_admin create-jobs \
        [--scope personal:owner] [--caller shelly] [--dry-run]

create-jobs makes the three jobs of the scope (idempotent). Nothing watches until they exist; the
first run of each watcher is a silent baseline. The kill switches `calendar_watch` and
`reminders_watch` (~/agent-harbor/config/awareness.json) stop them at the next hook tick.
DB writes only; nothing here reads EventKit, starts a process or calls a model.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _db(path: str | None):
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database

    p = Path(path) if path else CoordinatorConfig.from_env().db_path
    if not p.is_file():
        raise SystemExit(f"no database at {p}")
    db = Database(p)
    if db.one("SELECT 1 FROM schema_migration WHERE version=32") is None:
        raise SystemExit("migration 0032 is not applied yet (install and start the coordinator first)")
    return db


def main(argv: list[str] | None = None) -> int:
    from agent_harbor.awareness import calendar as C
    from agent_harbor.engine import budget as B
    from agent_harbor.engine.jobs import local_tz_name
    from agent_harbor.engine.matters import PERSONAL

    ap = argparse.ArgumentParser(prog="calendar_admin")
    ap.add_argument("--db")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    cj = sub.add_parser("create-jobs")
    cj.add_argument("--scope", default=PERSONAL.scope)
    cj.add_argument("--caller", default=PERSONAL.caller)
    cj.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    db = _db(a.db)
    if a.cmd == "status":
        rows = C.jobs(db)
        if not rows:
            print("no calendar jobs (create-jobs makes them)")
        for r in rows:
            cur = db.one("SELECT snapshot_path, updated_at FROM watch_cursor WHERE job_id=?", (r["job_id"],))
            print(
                f"job {r['job_id']} {C.source_of(r)} {r['scope']} {r['status']}"
                f" last run {r['last_run_at'] or '-'}"
                f" last good read {cur['updated_at'] if cur else '- (baseline not taken yet)'}"
            )
        return 0
    owner = B.owner_of(a.scope)
    if a.dry_run:
        have = {C.source_of(r) for r in C.jobs(db) if r["scope"] == a.scope}
        for src in C.SOURCES:
            print(
                f"{'exists' if src in have else 'would create'}: {C.TITLES[src]} ({a.scope}, owner {owner})"
            )
        return 0
    ids = C.create_jobs(db, caller=a.caller, scope=a.scope, owner=owner, tz=local_tz_name())
    print(f"created jobs {ids}" if ids else "all three jobs already exist")
    return 0


if __name__ == "__main__":
    sys.exit(main())
