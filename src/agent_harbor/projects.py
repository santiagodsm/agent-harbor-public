"""Admin commands for project folders (task 0064, the design notes).

    python -m agent_harbor.projects channel add --slug groceries --path ~/Documents/Projects/Groceries
    python -m agent_harbor.projects channel list
    python -m agent_harbor.projects channel rotate --slug groceries
    python -m agent_harbor.projects channel disable --slug groceries

`add` registers a project channel: the folder (string checks only: this command never reads the
folder, which may be under privacy-protected ~/Documents and is often run over SSH), a random token
written to <harbor home>/config/projects/<slug>.token (0600, directory 0700) and only its sha256 in
agent.sqlite. The Telegram topic is created by the coordinator on the program's first post (or by a
/projects pick). The token is never printed. Run on the mini as miniowner with the app venv:
~/agent-harbor/venv/bin/python -m agent_harbor.projects ...
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from agent_harbor.config import MINI_LOCAL_PROJECTS_ROOT, CoordinatorConfig
from agent_harbor.coordinator.channel import check_registration, new_token, token_hash
from agent_harbor.db.repository import Database
from agent_harbor.project_topics import DEFAULT_SCOPE

ACTOR = "admin:projects-cli"


def token_dir(home: Path) -> Path:
    return home / "config" / "projects"


def token_path(home: Path, slug: str) -> Path:
    return token_dir(home) / f"{slug}.token"


def write_token(home: Path, slug: str, token: str) -> Path:
    """Atomically write the token file 0600 (directory 0700). Never logs the value."""
    d = token_dir(home)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    final = token_path(home, slug)
    tmp = d / f".{slug}.token.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (token + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, final)
    return final


def _db(cfg: CoordinatorConfig) -> Database:
    if not cfg.db_path.is_file():
        raise SystemExit(f"no database at {cfg.db_path}: install and start the coordinator first")
    db = Database(cfg.db_path)
    if db.one("SELECT name FROM sqlite_master WHERE type='table' AND name='project_channel'") is None:
        db.close()
        raise SystemExit(
            "agent.sqlite has no project_channel table: install this version (migration 0025) first"
        )
    return db


def roots(cfg: CoordinatorConfig) -> list[str]:
    out = [str(cfg.projects_root), *[str(r) for r in cfg.local_projects_roots], str(MINI_LOCAL_PROJECTS_ROOT)]
    return list(dict.fromkeys(r.rstrip("/") for r in out))


def cmd_add(cfg: CoordinatorConfig, a) -> int:
    path = os.path.expanduser(a.path).rstrip("/")
    name = a.name or path.rpartition("/")[2]
    reason = check_registration(a.slug, path, name, a.machine, roots(cfg))
    if reason:
        print(f"refused: {reason}", file=sys.stderr)
        return 2
    db = _db(cfg)
    try:
        existing = db.one("SELECT * FROM project_channel WHERE slug=?", (a.slug,))
        if existing is not None:
            if existing["path"] != path or existing["machine"] != a.machine:
                print(f"refused: slug {a.slug} is already registered for {existing['path']}", file=sys.stderr)
                return 2
            if existing["status"] == "active" and token_path(cfg.home, a.slug).is_file() and not a.rotate:
                print(
                    f"{a.slug}: already registered for {path}; token file {token_path(cfg.home, a.slug)} "
                    "(use --rotate for a new token)"
                )
                return 0
        other = db.one(
            "SELECT slug FROM project_channel WHERE machine=? AND name=? AND slug!=? AND status='active'",
            (a.machine, name, a.slug),
        )
        if other is not None:
            print(f"refused: folder name {name} already has the channel {other['slug']}", file=sys.stderr)
            return 2
        token = new_token()
        now = db.now()
        with db.tx() as c:
            if existing is None:
                c.execute(
                    "INSERT INTO project_channel (slug, scope, machine, name, path, token_sha256, status,"
                    " created_by, created_at, updated_at) VALUES (?,?,?,?,?,?, 'active', ?,?,?)",
                    (a.slug, DEFAULT_SCOPE, a.machine, name, path, token_hash(token), ACTOR, now, now),
                )
            else:
                c.execute(
                    "UPDATE project_channel SET token_sha256=?, status='active', name=?, updated_at=?"
                    " WHERE slug=?",
                    (token_hash(token), name, now, a.slug),
                )
            # the file is written inside the transaction: if it fails, the new hash is not committed
            f = write_token(cfg.home, a.slug, token)
            db.audit(
                ACTOR,
                "channel.add" if existing is None else "channel.rotate",
                "ok",
                entity=f"project_channel:{a.slug}",
                metadata={"path": path, "machine": a.machine},
            )
    finally:
        db.close()
    print(f"{a.slug}: channel {'registered' if existing is None else 'token rotated'} for {path}")
    print(f"token file: {f} (0600; the token is not shown)")
    print(
        "The Telegram topic is created on the first post: "
        f"~/agent-harbor/bin/harbor-say --project {a.slug} --text 'hello'"
    )
    return 0


def cmd_list(cfg: CoordinatorConfig, a) -> int:
    db = _db(cfg)
    try:
        rows = db.query("SELECT * FROM project_channel ORDER BY slug")
        if not rows:
            print("no project channels")
        for r in rows:
            tf = token_path(cfg.home, r["slug"])
            print(
                f"{r['slug']}\t{r['status']}\t{r['machine']}\t{r['path']}\t"
                f"token file {'present' if tf.is_file() else 'MISSING'}"
            )
    finally:
        db.close()
    return 0


def cmd_disable(cfg: CoordinatorConfig, a) -> int:
    db = _db(cfg)
    try:
        with db.tx() as c:
            cur = c.execute(
                "UPDATE project_channel SET status='disabled', updated_at=? WHERE slug=?", (db.now(), a.slug)
            )
            if cur.rowcount != 1:
                print(f"no channel {a.slug}", file=sys.stderr)
                return 2
            db.audit(ACTOR, "channel.disable", "ok", entity=f"project_channel:{a.slug}")
    finally:
        db.close()
    try:
        token_path(cfg.home, a.slug).unlink()
    except FileNotFoundError:
        pass
    print(f"{a.slug}: disabled; token file removed (`channel add` with the same slug and path re-enables it)")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m agent_harbor.projects")
    p.add_argument("--home", help="harbor home (default: HARBOR_HOME or /Users/miniowner/agent-harbor)")
    sub = p.add_subparsers(dest="group", required=True)
    ch = sub.add_parser("channel", help="project channels for external programs (harbor-say)")
    cs = ch.add_subparsers(dest="cmd", required=True)
    add = cs.add_parser("add", help="register a folder's channel and make its token")
    add.add_argument("--slug", required=True)
    add.add_argument("--path", required=True, help="the project folder (absolute; ~ is expanded)")
    add.add_argument("--name", help="folder name (default: the last path component)")
    add.add_argument("--machine", default="mini-worker", choices=["mini-worker"])
    add.add_argument("--rotate", action="store_true", help="make a new token for an existing channel")
    rot = cs.add_parser("rotate", help="new token for a channel (same as add --rotate)")
    rot.add_argument("--slug", required=True)
    cs.add_parser("list", help="list channels")
    dis = cs.add_parser("disable", help="disable a channel and remove its token file")
    dis.add_argument("--slug", required=True)
    a = p.parse_args(argv)
    env = dict(os.environ)
    if a.home:
        env["HARBOR_HOME"] = a.home
    cfg = CoordinatorConfig.from_env(env)
    if a.cmd == "rotate":
        db = _db(cfg)
        row = db.one("SELECT * FROM project_channel WHERE slug=?", (a.slug,))
        db.close()
        if row is None:
            print(f"no channel {a.slug}", file=sys.stderr)
            return 2
        a = argparse.Namespace(
            slug=a.slug, path=row["path"], name=row["name"], machine=row["machine"], rotate=True
        )
        return cmd_add(cfg, a)
    return {"add": cmd_add, "list": cmd_list, "disable": cmd_disable}[a.cmd](cfg, a)


if __name__ == "__main__":
    raise SystemExit(main())
