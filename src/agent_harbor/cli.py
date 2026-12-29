"""`agent-harbor` command line: coordinator | worker | check-config | awareness (task 0077) |
failures list | show | backfill | replan (tasks 0100, 0101, 0121) | dev list | abandon (0123) |
incidents list | resolve (0123) | worker-plist (0123)."""

from __future__ import annotations

import argparse
import sys


def check_config() -> int:
    """Coordinator-side preflight (run as harbor): secrets present (values never printed), DB migrated."""
    from agent_harbor.config import WORKER_TOKEN_KEYS, ConfigError, CoordinatorConfig, read_secrets_env
    from agent_harbor.db.repository import Database

    cfg = CoordinatorConfig.from_env()
    try:
        values = read_secrets_env(cfg.secrets_path)
    except ConfigError as e:
        print(f"FAIL  secrets.env: {e}")
        return 1
    bad = 0
    for key in ("TELEGRAM_BOT_TOKEN", *WORKER_TOKEN_KEYS):
        n = len(values.get(key, ""))
        print(f"{'PASS' if n else 'FAIL'}  {key} {'present, %d chars' % n if n else 'missing'}")
        bad += 0 if n else 1
    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = Database(cfg.db_path)
    applied = db.migrate()
    mode = db.one("PRAGMA journal_mode")[0]
    print(f"PASS  database {cfg.db_path} (journal {mode}, migrations applied now: {applied or 'none'})")
    db.close()
    # task 0123 review: the pinned Claude Code binary the worker plist names must exist (a warning:
    # the coordinator itself runs without it)
    from agent_harbor.worker import plist_template

    for w in plist_template.pin_warnings(plist_template.installed_plist(cfg.home)):
        print(f"WARN  {w}")
    return 1 if bad else 0


def awareness(args) -> int:
    """Task 0077 (handoff section 11). `preview <kind> [args]` only enqueues a one-off engine step
    with deliver=preview (the worker runs it; the coordinator writes the result to
    <app home>/logs/preview/<kind>-<time>.txt, never Telegram). `status` is read-only.
    Neither migrates the database (the coordinator does) nor sends anything."""
    from agent_harbor.awareness import preview as PV
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database, migration_files

    cfg = CoordinatorConfig.from_env()
    if not cfg.db_path.is_file():
        print(f"FAIL  no database at {cfg.db_path}")
        return 1
    db = Database(cfg.db_path)
    try:
        if db.schema_version() != len(migration_files()):
            print(f"FAIL  database schema {db.schema_version()}, code expects {len(migration_files())}")
            return 1
        if args.aw == "status":
            from agent_harbor.awareness.status import status_lines

            print("\n".join(status_lines(db, cfg.home)))
            return 0
        kind = PV.get(args.kind)
        if kind is None or not PV.filled(args.kind):
            print(PV.not_available_text(args.kind))
            return 2
        try:
            kargs = PV.parse_args(kind, list(args.rest or []))
        except ValueError as e:
            print(f"FAIL  {e}")
            return 1
        from agent_harbor import agents as registry
        from agent_harbor.awareness.access import settings_scope
        from agent_harbor.profile import person_of_scope

        # 0121: the default is the person's real settings scope (`personal:<person>`): the old
        # default `personal` matched no job (0119 deploy). A bare `personal` maps the same way.
        person = args.person or person_of_scope(db.conn, args.scope or "personal")
        if not person:
            print(f"FAIL  no person for scope {args.scope or 'personal'!r}; pass --person")
            return 1
        if args.person and args.scope and args.scope != "personal":
            # review r2b minor (B3): a person and a scope that do not belong together are refused,
            # never silently rewritten (--person owner --scope personal:robin)
            owner = person_of_scope(db.conn, args.scope) or (
                args.scope.split(":", 1)[1] if args.scope.startswith("personal:") else None
            )
            if owner and owner != args.person:
                print(
                    f"FAIL  scope {args.scope!r} is {owner}'s, not {args.person}'s; fix --person or --scope"
                )
                return 1
        scope = settings_scope(person, args.scope)
        prof = registry.profile("mini-worker")
        caller = args.caller or (prof.base_name.lower() if prof is not None else "")
        if not caller:
            print("FAIL  no caller; pass --caller")
            return 1
        tid = PV.enqueue(db, cfg, kind.name, kargs, person=person, scope=scope, caller=caller)
        out = PV.preview_dir(cfg) / f"{kind.name}-<time>.txt"
        print(f"queued preview {kind.name} as task {tid}; result in {out}")
        return 0
    finally:
        db.close()


def failures(args) -> int:
    """Task 0100 (F1): the operator's view of the run_failure records (read-only, no Telegram,
    no migration). `list [--scope S] [--limit N] [--open]`, `show <n>` (full record, the raw error
    and the session's last message fenced as untrusted data). `backfill <task>` (0121) is the one
    write: the missing record of an old failure, owner scope only, no replan."""
    from agent_harbor import failures as F
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database, migration_files

    cfg = CoordinatorConfig.from_env()
    if not cfg.db_path.is_file():
        print(f"FAIL  no database at {cfg.db_path}")
        return 1
    db = Database(cfg.db_path)
    try:
        if db.schema_version() != len(migration_files()):
            print(f"FAIL  database schema {db.schema_version()}, code expects {len(migration_files())}")
            return 1
        if args.fl == "backfill":
            res = F.backfill(db, args.task)
            print(res.text)
            return 0 if res.ok else 2
        if args.fl == "show":
            rec = F.get(db, args.id)
            if rec is None:
                print(f"no failure {args.id}")
                return 2
            print(F.detail_text(rec, full=True))
            return 0
        from agent_harbor.profile import person_of_scope

        scope = args.scope
        person = args.person or person_of_scope(db.conn, scope)
        if not person:
            print(f"FAIL  no person for scope {scope!r}; pass --person")
            return 1
        print(F.list_text(db, person, scope, limit=args.limit, status="open" if args.open else None))
        return 0
    finally:
        db.close()


def incidents(args) -> int:
    """Task 0123: `incidents list [--all]` (read-only) and `incidents resolve <id> --reason "..."`
    (owner only; the same incidents.resolve() the Telegram Resolve button uses; no row deleted)."""
    from agent_harbor import dev_admin
    from agent_harbor import incidents as I
    from agent_harbor.config import CoordinatorConfig
    from agent_harbor.db.repository import Database, migration_files

    if args.inc == "resolve":
        who = dev_admin.agent_session()
        if who is not None:
            print(f"FAIL  owner only: refused inside {who}")
            return 3
        reason = " ".join(str(args.reason or "").split())
        if not reason:
            print("FAIL  a --reason is required")
            return 2
    cfg = CoordinatorConfig.from_env()
    if not cfg.db_path.is_file():
        print(f"FAIL  no database at {cfg.db_path}")
        return 1
    db = Database(cfg.db_path)
    try:
        if db.schema_version() != len(migration_files()):
            print(f"FAIL  database schema {db.schema_version()}, code expects {len(migration_files())}")
            return 1
        if args.inc == "list":
            print(I.list_text(db, limit=args.limit, all_=args.all))
            return 0
        inc = I.incident(db, args.id)
        if inc is None:
            print(f"no incident {args.id}")
            return 6
        if not I.resolve(db, args.id, dev_admin.CLI_ACTOR, reason):
            print(f"incident {args.id} is already {inc['status']}")
            return 4
        print(
            f"incident {args.id} resolved ({reason}); "
            "the Selfheal topic message is updated on the next delivery"
        )
        return 0
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agent-harbor")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("coordinator", help="run the coordinator (as harbor on the mini)")
    wk = sub.add_parser("worker", help="run a worker daemon (as the worker's own user)")
    wk.add_argument("--lane", choices=["chat"], default=None, help="task 0130: run the mini's chat lane")
    sub.add_parser("check-config", help="coordinator preflight: secrets present, database migrated")
    aw = sub.add_parser("awareness", help="awareness previews and status (task 0077)")
    aws = aw.add_subparsers(dest="aw", required=True)
    pv = aws.add_parser("preview", help="enqueue a one-off preview step (no Telegram)")
    pv.add_argument("--person", default=None, help="whose data (default: the person of --scope)")
    pv.add_argument(
        "--scope", default=None, help="scope (default: the person's settings scope, personal:<person>)"
    )
    pv.add_argument("--caller", default=None, help="agent name (default: the mini worker's name)")
    pv.add_argument("kind")
    pv.add_argument("rest", nargs=argparse.REMAINDER)
    aws.add_parser("status", help="counts, hook jobs, switches, today's engine runs, outbound last hour")
    fl = sub.add_parser("failures", help="failed runs: list | show <n> | replan <task> (tasks 0100, 0101)")
    fls = fl.add_subparsers(dest="fl", required=True)
    fll = fls.add_parser("list", help="the last failed runs of a scope, plain words")
    fll.add_argument("--scope", default="personal:owner", help="scope (default: personal:owner)")
    fll.add_argument("--person", default=None, help="whose records (default: the person of --scope)")
    fll.add_argument("--limit", type=int, default=10)
    fll.add_argument("--open", action="store_true", help="only unresolved ones")
    flsh = fls.add_parser("show", help="one record in full")
    flsh.add_argument("id", type=int)
    fbf = fls.add_parser(
        "backfill", help="write the missing failure record of a task that failed before F1 (no replan)"
    )
    fbf.add_argument("task", type=int)
    frp = fls.add_parser("replan", help="replan the latest failure of a request now (operator, F2)")
    frp.add_argument("task", type=int)
    frp.add_argument(
        "--fresh",
        action="store_true",
        help="owner: one more diagnosis although one already ran (once per record, task 0126)",
    )
    dv = sub.add_parser("dev", help="change tracks: list | abandon <track_id> --reason (task 0123)")
    dvs = dv.add_subparsers(dest="dv", required=True)
    dvl = dvs.add_parser("list", help="change tracks not merged or rejected")
    dvl.add_argument("--all", action="store_true", help="every track")
    dva = dvs.add_parser("abandon", help="owner: abandon a stuck change (branch and rows kept)")
    dva.add_argument("track_id", type=int)
    dva.add_argument("--reason", required=True)
    ic = sub.add_parser("incidents", help="selfheal incidents: list | resolve <id> --reason (task 0123)")
    ics = ic.add_subparsers(dest="inc", required=True)
    icl = ics.add_parser("list", help="open and muted incidents")
    icl.add_argument("--all", action="store_true", help="latest of any status")
    icl.add_argument("--limit", type=int, default=20)
    icr = ics.add_parser("resolve", help="owner: resolve one, like the Resolve button")
    icr.add_argument("id", type=int)
    icr.add_argument("--reason", required=True)
    wp = sub.add_parser("worker-plist", help="print the MacBook worker LaunchAgent with the pinned claude")
    wp.add_argument("--home", required=True)
    wp.add_argument("--coordinator-url", required=True)
    wp.add_argument("--agent-name", required=True)
    wp.add_argument("--pinned", default=None, help="default: config.PINNED_CLAUDE_VERSION")
    wp.add_argument("--template", default=None, help="default: the repo's launchd/ template")
    args = p.parse_args(argv)
    if args.cmd == "dev":
        from agent_harbor import dev_admin

        return dev_admin.cli(args)
    if args.cmd == "incidents":
        return incidents(args)
    if args.cmd == "worker-plist":
        from agent_harbor.worker import plist_template

        return plist_template.cli(args)
    if args.cmd == "failures" and args.fl == "replan":
        from agent_harbor import replan

        return replan.cli(args)
    if args.cmd == "awareness":
        return awareness(args)
    if args.cmd == "failures":
        return failures(args)
    if args.cmd == "coordinator":
        from agent_harbor.coordinator.main import main as run

        return run()
    if args.cmd == "worker":
        from agent_harbor.worker.daemon import main as run

        if args.lane:  # task 0130: same as HARBOR_WORKER_LANE=chat (the plist passes the flag)
            import os

            os.environ["HARBOR_WORKER_LANE"] = args.lane
        return run()
    return check_config()


if __name__ == "__main__":
    sys.exit(main())
