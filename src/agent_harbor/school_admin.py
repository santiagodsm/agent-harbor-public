"""Operator commands for the school brief (task 0112 S1). Run on the mini as miniowner:

    ~/agent-harbor/venv/bin/python -m agent_harbor.school_admin seed [--dry-run]
    ~/agent-harbor/venv/bin/python -m agent_harbor.school_admin status
    ~/agent-harbor/venv/bin/python -m agent_harbor.school_admin resume --child stefanie
    ~/agent-harbor/venv/bin/python -m agent_harbor.school_admin enroll --child maya \
        --year 2027-2028 --grade 3 --note "parent override: ..."

`seed` creates the two child profiles (Maya grade 2, Stefanie grade 4 at Example Academy),
their dated enrollment, the source bindings (the URLs from the settings file;
school mail by sender domain; calendar) and one school job per child (daily 15:30). Idempotent.
It pauses an older single-URL web job on the same URLs (the `school` kind replaces it).
`enroll` is the parent override (a repeated or skipped grade, a school change): it records the
override as the evidence and makes that year's grade active; the URL binding is NOT invented:
the next check follows the school's own navigation, or `--page` sets a page the owner gives.

DB writes go through the coordinator's `Database` (busy timeout, WAL), safe while it runs. Nothing
here fetches a page or calls a model.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent_harbor import school as S
from agent_harbor import school_discovery as D

CALLER, SCOPE, OWNER = S.PERSONAL
PERSON = OWNER


def _db(path: str | None):
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database

    p = Path(path) if path else CoordinatorConfig.from_env().db_path
    if not p.is_file():
        raise SystemExit(f"no database at {p}")
    db = Database(p)
    if db.one("SELECT 1 FROM schema_migration WHERE version=44") is None:
        raise SystemExit("migration 0044 is not applied yet (deploy and start the coordinator first)")
    return db


def enroll(db, child: str, year: str, grade: str, note: str, page: str | None = None) -> str:
    p = S.profile(db, PERSON, SCOPE, child)
    if p is None:
        raise SystemExit(f"no school profile for {child} (run seed first)")
    if not D.years_in(year) or D.years_in(year)[0] != year:
        raise SystemExit("year must look like 2027-2028")
    if page is not None and not (page.startswith("https://") and D.same_site(page, S.MAIL_SENDER_DOMAIN)):
        raise SystemExit("page must be an https address on the school's own site")
    now = db.now()
    ev = [{"kind": "parent_override", "note": note[:300], "at": now}]
    with db.tx() as c:
        c.execute(
            "UPDATE child_enrollment SET status='past', updated_at=? WHERE child_id=? AND status='active'",
            (now, p["child_id"]),
        )
        c.execute(
            "INSERT INTO child_enrollment (child_id, person, scope, academic_year, grade, status, "
            "effective_from,"
            " evidence, verified_at, created_at, updated_at) VALUES (?,?,?,?,?, 'active', ?, ?, ?, ?, ?)"
            " ON CONFLICT (child_id, academic_year) DO UPDATE SET grade=excluded.grade, status='active',"
            " evidence=excluded.evidence, verified_at=excluded.verified_at, updated_at=excluded.updated_at",
            (
                p["child_id"],
                PERSON,
                SCOPE,
                year,
                grade,
                D.year_bounds(year)[0].isoformat(),
                json.dumps(ev),
                now,
                now,
                now,
            ),
        )
        e = c.execute(
            "SELECT enrollment_id FROM child_enrollment WHERE child_id=? AND academic_year=?",
            (p["child_id"], year),
        ).fetchone()
        if page:
            c.execute(
                "UPDATE school_source SET status='paused', note='previous binding (override)', updated_at=?"
                " WHERE child_id=? AND kind IN ('grade_page','newsletter_archive') AND status='active'",
                (now, p["child_id"]),
            )
            c.execute(
                "INSERT INTO school_source (child_id, enrollment_id, person, scope, kind, url, status, note,"
                " created_at, updated_at) VALUES (?,?,?,?, 'grade_page', ?, 'active', 'given by Owner', "
                "?, ?)",
                (p["child_id"], e["enrollment_id"], PERSON, SCOPE, page, now, now),
            )
    db.audit(
        "cli",
        "school.enroll",
        "ok",
        entity=f"child_profile:{p['child_id']}",
        metadata={"year": year, "grade": grade},
    )
    return f"{child}: grade {grade} active for {year} (parent override recorded)"


def resume(db, child: str) -> str:
    """After a pause for review (structure change, repeated failure): the active grade's sources
    are re-activated with a fresh structure baseline and the job runs again at its next 15:30."""
    p = S.profile(db, PERSON, SCOPE, child)
    if p is None:
        raise SystemExit(f"no school profile for {child}")
    enr = S.enrollment(db, p["child_id"])
    now = db.now()
    with db.tx() as c:
        c.execute(
            "UPDATE school_source SET status='active', structure_sha256=NULL, consecutive_failures=0,"
            " updated_at=? WHERE child_id=? AND kind IN ('grade_page','newsletter_archive')"
            " AND status IN ('paused','broken','stale') AND (enrollment_id IS NULL OR enrollment_id=?)",
            (now, p["child_id"], enr["enrollment_id"] if enr else None),
        )
        c.execute(
            "UPDATE job SET status='active', consecutive_failures=0, updated_at=? WHERE job_id=?",
            (now, p["job_id"]),
        )
    db.audit("cli", "school.resume", "ok", entity=f"child_profile:{p['child_id']}")
    return f"{child}: sources re-activated (new structure baseline), job active"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="school_admin")
    ap.add_argument("--db", help="agent.sqlite (default: the coordinator's)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed", help="create the child profiles, sources and the two school jobs")
    s.add_argument("--dry-run", action="store_true", help="print what would be created; change nothing")
    sub.add_parser("status", help="each child's grade, sources, last issue and brief")
    e = sub.add_parser("enroll", help="parent override of a child's grade for a school year")
    e.add_argument("--child", required=True)
    e.add_argument("--year", required=True)
    e.add_argument("--grade", required=True)
    e.add_argument("--note", default="parent override")
    e.add_argument("--page", help="the grade page Owner gives (school site, https)")
    r = sub.add_parser("resume", help="after a review: re-activate a paused child's sources and job")
    r.add_argument("--child", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "seed" and a.dry_run:
        for c in S.SEED:
            print(
                json.dumps(
                    {
                        "child": c["child"],
                        "grade": c["grade"],
                        "upcoming": c["upcoming"],
                        "sources": c["sources"],
                    }
                )
            )
        return 0
    db = _db(a.db)
    try:
        if a.cmd == "seed":
            for line in S.seed(db, person=PERSON, scope=SCOPE, caller=CALLER, owner=OWNER):
                print(line)
        elif a.cmd == "resume":
            print(resume(db, a.child.lower()))
        elif a.cmd == "enroll":
            print(enroll(db, a.child.lower(), a.year, a.grade, a.note, a.page))
        else:
            print(S.status(db, PERSON, SCOPE).text)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
