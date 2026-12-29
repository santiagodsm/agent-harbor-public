"""Operator commands for the email path (the design notes). Run on the mini as miniowner,
only after the permissions session (PERSONAL_AGENT 6.7):

    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.email_admin create-watcher --account <id>
    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.email_admin status
    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.email_admin reset-connector harbor_mac:mail

DB writes go through the same `Database` class as the coordinator (busy timeout 10 s, WAL), so
they are safe while it runs. Nothing here reads Mail, starts the helper or calls a model.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent_harbor.engine import probe_mail as P

DEFAULT_ALLOWLIST = Path.home() / "agent-harbor" / "config" / P.ALLOWLIST_FILE
# integration (wave B): the mail watcher lives in the personal bot's engine scope
# `personal:owner` (= engine.matters.PERSONAL, like web_admin), not the files scope `personal`.
# The email path keys everything on job["scope"] (mail_item, engine_action/task/approval,
# engine_connector, W22's rules, the matter lookups, the matter desk's mail_item check), and
# /jobs, /watch, the digest and Shelly's engine tool read `personal:owner`: a job in
# `personal` was invisible there and missed the standing rules. harbor-files scopes (`personal`,
# file_intake.SCOPE) are a different namespace and do not change. A watcher created by older code
# is moved with the one-time UPDATE in OPERATIONS 25.4.
CALLER, SCOPE, OWNER = "shelly", "personal:owner", "owner"


def _db(path: str | None):
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database

    p = Path(path) if path else CoordinatorConfig.from_env().db_path
    if not p.is_file():
        raise SystemExit(f"no database at {p}")
    db = Database(p)
    if db.one("SELECT 1 FROM schema_migration WHERE version=19") is None:
        raise SystemExit("migration 0019 is not applied yet (install and start the coordinator first)")
    return db


def create_watcher(db, accounts: list[str], every: str, allowlist: Path, backfill: bool = False) -> int:
    from agent_harbor.engine.jobs import local_tz_name
    from agent_harbor.engine.store import EngineStore, JobSpec

    enabled, allowed = P.read_allowlist(allowlist)
    if not enabled:
        raise SystemExit(f"{allowlist}: missing, empty or not enabled; write it in the setup session first")
    bad = [a for a in accounts if a not in allowed]
    if bad or not accounts:
        raise SystemExit(f"accounts not on the allowlist: {bad or '(none given)'}")
    existing = [
        r
        for r in db.query(
            "SELECT job_id, config FROM job WHERE kind='watch' AND status IN ('active','paused','failing')"
        )
        if json.loads(r["config"] or "{}").get("source") == "mail"
    ]
    if existing:
        raise SystemExit(f"a mail watcher already exists (job {existing[0]['job_id']}); change it instead")
    spec = JobSpec(
        caller=CALLER,
        scope=SCOPE,
        owner=OWNER,
        creator="owner",
        kind="watch",
        title="Mail: " + ", ".join(accounts),
        schedule=f"every {every}",
        tz=local_tz_name(),
        config={"source": "mail", "accounts": accounts, "drop_noreply": True, "backfill": bool(backfill)},
        catch_up="once",
    )
    return EngineStore(db).create_job(spec)


def status(db) -> str:
    lines = []
    for r in db.query(
        "SELECT job_id, status, schedule, next_run_at, consecutive_failures, config FROM job"
        " WHERE kind='watch'"
    ):
        cfg = json.loads(r["config"] or "{}")
        lines.append(
            f"job {r['job_id']} {r['status']} {r['schedule']} next {r['next_run_at']} "
            f"failures {r['consecutive_failures']} source {cfg.get('source')} accounts {cfg.get('accounts')}"
        )
    for r in db.query(
        "SELECT connector, scope, state, reason, since FROM engine_connector ORDER BY connector"
    ):
        lines.append(
            f"connector {r['connector']} ({r['scope']}): {r['state']} since {r['since']} {r['reason'] or ''}"
        )
    for r in db.query("SELECT state, decision, COUNT(*) AS n FROM engine_action GROUP BY state, decision"):
        lines.append(f"actions {r['decision']}/{r['state']}: {r['n']}")
    n = db.one("SELECT COUNT(*) FROM mail_item")[0]
    lines.append(f"mail items recorded: {n}")
    return "\n".join(lines) or "no mail watcher"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="email_admin")
    ap.add_argument("--db", help="agent.sqlite (default: the coordinator's)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-watcher", help="create the mail watcher job (after the setup session)")
    c.add_argument("--account", action="append", required=True, help="Mail account id on the allowlist")
    c.add_argument("--every", default="5m", help="interval, at least 5m (decision 10)")
    c.add_argument("--backfill", action="store_true", help="triage the last 7 days on the first run")
    c.add_argument("--allowlist", default=str(DEFAULT_ALLOWLIST))
    sub.add_parser("status", help="watchers, connectors, action counts")
    r = sub.add_parser("reset-connector", help="mark a connector usable again after a setup session")
    r.add_argument("connector")
    r.add_argument("--scope", default=SCOPE)
    a = ap.parse_args(argv)
    db = _db(a.db)
    try:
        if a.cmd == "create-watcher":
            jid = create_watcher(db, a.account, a.every, Path(a.allowlist), a.backfill)
            print(f"created mail watcher job {jid}; first run is a baseline (nothing triaged)")
        elif a.cmd == "status":
            print(status(db))
        else:
            from agent_harbor.engine.email_path import reset_connector

            done = reset_connector(db, a.connector, a.scope)
            print("reset" if done else "nothing to reset (not failing)")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
