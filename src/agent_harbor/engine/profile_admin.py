"""Operator commands for the profile learning job (task 0070; the design notes). Run on the
mini as miniowner, after the install that brings migration 0026 (the coordinator seeds the
profile at its first start):

    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.profile_admin status
    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.profile_admin create-job [--dry-run]
    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.profile_admin run-now

create-job: the weekly learning job (Sunday 04:00 local, before the 18:00 review). Its first run
is the backfill (last 12 months of Sent mail, at most 400 emails). run-now: fire the job at the
next scheduler tick (use it once for the initial backfill instead of waiting for Sunday).

DB writes go through the same `Database` class as the coordinator (busy timeout, WAL). Nothing here
reads Mail, starts a process or calls a model.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

CALLER, SCOPE, OWNER = "shelly", "personal:owner", "owner"  # = engine.matters.PERSONAL
SCHEDULE = "cron 0 4 * * 0"  # Sunday 04:00 local
TITLE = "Profile: learn from Sent mail"


def _db(path: str | None):
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database

    p = Path(path) if path else CoordinatorConfig.from_env().db_path
    if not p.is_file():
        raise SystemExit(f"no database at {p}")
    db = Database(p)
    if db.one("SELECT 1 FROM schema_migration WHERE version=26") is None:
        raise SystemExit("migration 0026 is not applied yet (install and start the coordinator first)")
    return db


def style_jobs(db) -> list:
    from agent_harbor.engine.profile_path import is_style

    return [
        r
        for r in db.query("SELECT * FROM job WHERE kind='run' AND status IN ('active','paused','failing')")
        if is_style(r)
    ]


def create_job(db, dry_run: bool = False) -> tuple[int | None, str]:
    from agent_harbor.engine.jobs import local_tz_name
    from agent_harbor.engine.store import EngineStore, JobSpec

    have = style_jobs(db)
    if have:
        return int(have[0]["job_id"]), f"job {have[0]['job_id']} already exists ({have[0]['status']})"
    if db.one("SELECT 1 FROM profile_person WHERE person=?", (OWNER,)) is None:
        raise SystemExit("no profile for owner yet: start the coordinator once (it seeds the profile)")
    spec = JobSpec(
        caller=CALLER,
        scope=SCOPE,
        owner=OWNER,
        creator="owner",
        kind="run",
        title=TITLE,
        schedule=SCHEDULE,
        tz=local_tz_name(),
        config={"source": "style"},
        catch_up="once",
    )
    if dry_run:
        return None, f"would create: {TITLE!r}, {SCHEDULE} ({spec.tz}), config {json.dumps(spec.config)}"
    jid = EngineStore(db).create_job(spec)
    row = db.one("SELECT next_run_at FROM job WHERE job_id=?", (jid,))
    return (
        jid,
        f"created job {jid}: first run {row['next_run_at']} (UTC); run-now starts the backfill earlier",
    )


def run_now(db) -> str:
    have = style_jobs(db)
    if not have:
        raise SystemExit("no learning job: create-job first")
    j = have[0]
    if j["status"] != "active":
        raise SystemExit(f"job {j['job_id']} is {j['status']}; resume it first (/job {j['job_id']})")
    now = db.now()
    with db.tx() as c:
        c.execute("UPDATE job SET next_run_at=?, updated_at=? WHERE job_id=?", (now, now, j["job_id"]))
        db.audit("owner", "profile.learn_now", "ok", entity=f"job:{j['job_id']}")
    return f"job {j['job_id']} fires at the next scheduler tick (about a minute); watch /profile learn"


def status(db) -> str:
    from agent_harbor import profile as PF

    lines = []
    store = PF.ProfileStore(db)
    vid, content = store.content(OWNER)
    lines.append(f"profile version {vid}, {PF.total_chars(content)} chars" if vid else "no profile yet")
    st = db.one("SELECT * FROM profile_learn_state WHERE person=?", (OWNER,))
    lines.append(
        f"learn state: last_sent_at {st['last_sent_at']}, last run {st['last_run_at']},"
        f" analysed {st['analysed']}"
        if st
        else "learn state: never run (the first run is the backfill)"
    )
    for j in style_jobs(db):
        lines.append(f"job {j['job_id']} {j['status']} {j['schedule']} next {j['next_run_at']}")
    pend = db.one("SELECT COUNT(*) AS n FROM profile_proposal WHERE person=? AND status='pending'", (OWNER,))
    corr = db.one("SELECT COUNT(*) AS n FROM profile_correction WHERE person=? AND used_at IS NULL", (OWNER,))
    lines.append(f"pending proposals {pend['n']}, unused corrections {corr['n']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="profile_admin")
    ap.add_argument("--db", help="agent.sqlite (default: the coordinator's)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cj = sub.add_parser("create-job")
    cj.add_argument("--dry-run", action="store_true")
    sub.add_parser("run-now")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    db = _db(a.db)
    if a.cmd == "create-job":
        print(create_job(db, a.dry_run)[1])
    elif a.cmd == "run-now":
        print(run_now(db))
    else:
        print(status(db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
