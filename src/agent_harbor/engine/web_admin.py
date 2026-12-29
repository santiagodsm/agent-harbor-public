"""Operator commands for web jobs and the engine budget (the design notes). Run on the mini as
miniowner:

    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.web_admin create-school-job --url <URL> \\
        [--region-id <element id>] [--login "<1Password item name>"] [--dry-run]
    ~/agent-harbor/venv/bin/python -m agent_harbor.engine.web_admin status

The school job (PA 7.4, decision 5) is a `run` job, Thursdays 16:00 local, from the template
`config/school-job.json`. The template has no URL: the job does not exist until the owner gives the
URL. A site that needs a login takes the NAME of a 1Password item, never a password; login sites
are phase 4 (browser automation), so such a job is created paused and says why.

DB writes go through the same `Database` class as the coordinator (busy timeout, WAL), so they are
safe while it runs. Nothing here fetches a page, starts a process or calls a model.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent_harbor.engine import web as W

CALLER, SCOPE, OWNER = "shelly", "personal:owner", "owner"  # = engine.matters.PERSONAL
TEMPLATE = "school-job.json"
DEFAULT_TEMPLATE = {
    "title": "School website",
    "schedule": "cron 0 16 * * 4",  # decision 5: Thursday 16:00 local
    "catch_up": "once",
    "config": {"source": "web", "url": "", "pdfs": True, "category": "family", "first_run": "extract"},
}


def template_path() -> Path | None:
    """The copy packaged with the app (pyproject force-include), else the source checkout's."""
    here = Path(__file__).resolve()
    for p in (
        here.parent.parent / "catalog_data" / "config" / TEMPLATE,
        here.parents[3] / "config" / TEMPLATE,
    ):
        if p.is_file():
            return p
    return None


def load_template() -> dict:
    p = template_path()
    if p is None:
        return json.loads(json.dumps(DEFAULT_TEMPLATE))
    data = json.loads(p.read_text())
    return {k: data[k] for k in ("title", "schedule", "catch_up", "config") if k in data}


def _db(path: str | None):
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database

    p = Path(path) if path else CoordinatorConfig.from_env().db_path
    if not p.is_file():
        raise SystemExit(f"no database at {p}")
    db = Database(p)
    if db.one("SELECT 1 FROM schema_migration WHERE version=20") is None:
        raise SystemExit("migration 0020 is not applied yet (install and start the coordinator first)")
    return db


def school_spec(url: str, region_id: str | None = None, login: str | None = None, title: str | None = None):
    """The JobSpec of the school job, checked (ValueError on a bad URL or setting)."""
    from agent_harbor.engine.jobs import local_tz_name
    from agent_harbor.engine.store import JobSpec

    t = load_template()
    cfg = dict(t.get("config") or {})
    cfg["url"] = url
    if region_id:
        cfg["region"] = {"id": region_id}
    if login:
        cfg["login"] = login
    cfg = W.check_config(cfg, "run")
    return JobSpec(
        caller=CALLER,
        scope=SCOPE,
        owner=OWNER,
        creator="owner",
        kind="run",
        title=(title or t.get("title") or "School website")[:200],
        schedule=t.get("schedule") or DEFAULT_TEMPLATE["schedule"],
        tz=local_tz_name(),
        brief=cfg.get("brief", ""),
        config=cfg,
        catch_up=t.get("catch_up") or "once",
    )


def create_school_job(
    db, url: str, region_id: str | None = None, login: str | None = None
) -> tuple[int, str]:
    from agent_harbor.engine.store import EngineStore

    spec = school_spec(url, region_id, login)
    from agent_harbor import school as S  # task 0112 (S1): the `school` kind replaces this watch

    if S.MAIL_SENDER_DOMAIN and W.host_of(spec.config["url"]).endswith(S.MAIL_SENDER_DOMAIN):
        raise SystemExit(f"{S.SCHOOL} pages are read by the school brief: run school_admin seed")
    for r in db.query("SELECT job_id, config FROM job WHERE status IN ('active','paused','failing')"):
        if json.loads(r["config"] or "{}").get("url") == spec.config["url"]:
            raise SystemExit(f"job {r['job_id']} already reads {spec.config['url']}; change that one instead")
    store = EngineStore(db)
    jid = store.create_job(spec)
    if login:
        store.set_status(jid, "paused", "owner")
        return jid, "paused: login sites need phase 4 (browser automation); nothing is fetched"
    row = store.job(jid)
    return jid, f"active, first run {row['next_run_at']} (UTC)"


def status(db) -> str:
    from agent_harbor.engine import budget as B

    lines = []
    for r in db.query(
        "SELECT job_id, kind, status, title, schedule, next_run_at, consecutive_failures, config FROM job"
        " WHERE kind IN ('watch','run') ORDER BY job_id"
    ):
        cfg = json.loads(r["config"] or "{}")
        if cfg.get("source") != "web":
            continue
        last = db.one(
            "SELECT outcome, checked_at, error FROM web_check WHERE job_id=?"
            " ORDER BY checked_at DESC LIMIT 1",
            (r["job_id"],),
        )
        tail = " never run"
        if last:
            tail = f" last {last['outcome']} at {last['checked_at']} {last['error'] or ''}"
        lines.append(
            f"job {r['job_id']} {r['kind']} {r['status']} '{r['title']}' {r['schedule']}"
            f" next {r['next_run_at']} failures {r['consecutive_failures']} url {cfg.get('url')}" + tail
        )
    lines += B.usage_lines(db, OWNER, 7)
    return "\n".join(lines) or "no web job"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="web_admin")
    ap.add_argument("--db", help="agent.sqlite (default: the coordinator's)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-school-job", help="create the Thursday 16:00 school job (PA 7.4)")
    c.add_argument("--url", required=True, help="the school website page to read")
    c.add_argument("--region-id", help="element id of the part of the page to compare (optional)")
    c.add_argument("--login", help="NAME of the 1Password item if the site needs a login (never a password)")
    c.add_argument("--dry-run", action="store_true", help="check and print the job; create nothing")
    sub.add_parser("status", help="web jobs, last checks, engine budget")
    a = ap.parse_args(argv)
    if a.cmd == "create-school-job" and a.dry_run:
        try:
            spec = school_spec(a.url, a.region_id, a.login)
        except ValueError as e:
            raise SystemExit(f"refused: {e}") from None
        out = {"title": spec.title, "schedule": spec.schedule, "tz": spec.tz, "config": spec.config}
        print(json.dumps(out))
        return 0
    db = _db(a.db)
    try:
        if a.cmd == "create-school-job":
            try:
                jid, state = create_school_job(db, a.url, a.region_id, a.login)
            except ValueError as e:
                raise SystemExit(f"refused: {e}") from None
            print(f"created school job {jid}: {state}")
        else:
            print(status(db))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
