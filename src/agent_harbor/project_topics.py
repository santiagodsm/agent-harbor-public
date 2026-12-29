"""Project directories and the topics bound to them (WP4 /projects). Shared and caller-neutral.

Nothing here knows about Telegram objects or a particular bot: callers (the personal bot's
gateway today, a future family bot) pass a `scope`, a chat id and a thread id. The pieces:

- listing: the mini's projects are the directories under /Volumes/HomeData/Projects, listed by the
  coordinator itself in a worker thread with a timeout (never blocking the asyncio loop), after
  the HomeData volume UUID check (fail closed: if the drive is absent the mini has no projects,
  and nothing on the internal disk is ever listed in its place). Other machines (the MacBook)
  report their own `~/Projects` listing in their heartbeat; the coordinator keeps the last one.
- bindings: one row per (scope, chat, machine, project) holding the forum topic created for it.
  The topic row carries the owning machine as its target, so every message there runs on that
  machine; the lease then carries the project directory as the working directory (`workdir`).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from agent_harbor import homedata_io
from agent_harbor.volume_guard import VolumeUnavailable, require_volume

DEFAULT_SCOPE = "personal"
TOPIC_PREFIX = "projdir:"  # topic_key of a project-directory topic: projdir:<machine>:<name>
MAX_PROJECTS = 200
# one-letter machine codes keep the Telegram callback data under its 64-byte limit
MACHINES: dict[str, tuple[str, str]] = {
    "mini-worker": ("m", "Mac mini"),
    "macbook-worker": ("b", "MacBook"),
}
CODE_TO_MACHINE = {code: agent for agent, (code, _) in MACHINES.items()}
PICK_PREFIX = "pj:"


def machine_label(agent_id: str) -> str:
    return MACHINES.get(agent_id, ("?", agent_id))[1]


def valid_project_name(name: str) -> bool:
    """A single directory name: no separators, not hidden, no control characters."""
    return (
        bool(name)
        and len(name) <= 200
        and "/" not in name
        and "\x00" not in name
        and not name.startswith(".")
        and name not in (".", "..")
        and all(ch.isprintable() for ch in name)
    )


def list_project_dirs(root: Path, exclude: tuple[str, ...] = ()) -> list[str]:
    """Directory names directly under `root` (symlinks are not followed, hidden entries and
    `exclude` skipped), sorted case-insensitively, at most MAX_PROJECTS. Blocking: call it from a
    thread when `root` is on an external volume."""
    out: list[str] = []
    with os.scandir(root) as it:
        for entry in it:
            if entry.name in exclude or not valid_project_name(entry.name):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    out.append(entry.name)
            except OSError:
                continue
    out.sort(key=str.casefold)
    return out[:MAX_PROJECTS]


VolumeCheck = Callable[[Path, str], object]


def list_homedata_projects(
    root: Path,
    mount: Path,
    uuid: str,
    exclude: tuple[str, ...] = (),
    volume_check: VolumeCheck = require_volume,
) -> list[str]:
    """Blocking. Raises VolumeUnavailable when HomeData is not the expected volume (never lists a
    directory on the internal disk in its place)."""
    root, mount = Path(root), Path(mount)
    if mount != root and mount not in root.parents:
        raise VolumeUnavailable(f"{root} is not on {mount}")
    volume_check(mount, uuid)
    if not root.is_dir():
        raise VolumeUnavailable(f"{root} does not exist on the mounted volume")
    return list_project_dirs(root, exclude)


def list_local_projects(root: Path, exclude: tuple[str, ...] = ()) -> list[str]:
    """Blocking (task 0064): a project root on the internal disk. Raises FileNotFoundError when it
    is missing. Call it through homedata_io (thread + timeout): it may be privacy-protected."""
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(str(root))
    return list_project_dirs(root, exclude)


def on_homedata(path: str, cfg) -> bool:
    """The folder is directly under the HomeData projects root (codable folders, task 0039)."""
    root = str(cfg.projects_root).rstrip("/")
    return path.startswith(root + "/") and "/" not in path[len(root) + 1 :]


@dataclass(frozen=True)
class ProjectRef:
    machine: str
    name: str
    path: str

    @property
    def pick(self) -> str:
        return pick_token(self.machine, self.name)


@dataclass
class Catalog:
    projects: list[ProjectRef] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # human-readable: what could not be listed

    def find_pick(self, data: str) -> ProjectRef | None:
        return next((p for p in self.projects if p.pick == data), None)


def pick_token(machine: str, name: str) -> str:
    """Callback data for one project button: pj:<machine code>:<16 hex of sha256>. Short (Telegram
    allows 64 bytes) and resolved again against a fresh listing when pressed."""
    code = MACHINES[machine][0]
    digest = hashlib.sha256(f"{machine}\x00{name}".encode()).hexdigest()[:16]
    return f"{PICK_PREFIX}{code}:{digest}"


def is_pick(data: str | None) -> bool:
    return bool(data) and data.startswith(PICK_PREFIX)


# ---- machine listings reported by workers -------------------------------------------------------


def save_machine_listing(db, agent_id: str, root: str, names: list[str]) -> None:
    clean = sorted({n for n in names if valid_project_name(n)}, key=str.casefold)[:MAX_PROJECTS]
    if not root.startswith("/"):
        return  # a relative root cannot locate anything; ignore the report
    with db.tx() as c:
        c.execute(
            "INSERT INTO machine_project_listing (agent_id, root, names, reported_at) VALUES (?,?,?,?)"
            " ON CONFLICT (agent_id) DO UPDATE SET root=excluded.root, names=excluded.names,"
            " reported_at=excluded.reported_at",
            (agent_id, root.rstrip("/") or "/", json.dumps(clean), db.now()),
        )


def machine_listing(db, agent_id: str) -> sqlite3.Row | None:
    return db.one("SELECT * FROM machine_project_listing WHERE agent_id=?", (agent_id,))


async def catalog(db, cfg, volume_check: VolumeCheck = require_volume) -> Catalog:
    """Projects on both machines. The mini part comes from HomeData (thread + timeout + volume
    guard); the MacBook part from its last heartbeat report."""
    from agent_harbor.config import PROJECTS_EXCLUDE

    cat = Catalog()
    root = Path(cfg.projects_root)
    try:
        # WP1's shared helper: own daemon thread, hard timeout, bounded outstanding calls
        names = await homedata_io.run(
            list_homedata_projects,
            root,
            Path(cfg.homedata_mount),
            cfg.homedata_uuid,
            PROJECTS_EXCLUDE,
            volume_check,
            timeout=cfg.projects_list_timeout_s,
        )
        cat.projects += [ProjectRef("mini-worker", n, str(root / n)) for n in names]
    except VolumeUnavailable:
        cat.notes.append("The Mac mini drive (HomeData) is unavailable, so mini projects are not listed.")
    except homedata_io.DriveNotResponding:  # before OSError: it is a subclass
        cat.notes.append(
            f"The Mac mini drive (HomeData) did not answer within {cfg.projects_list_timeout_s:g} s; "
            "mini projects are not listed."
        )
    except OSError as e:
        cat.notes.append(f"Could not list the Mac mini projects ({type(e).__name__}).")
    # task 0064: more mini roots on the internal disk (~/Documents/Projects, privacy-protected: only
    # the Full Disk Access Python reads it, in a thread with the same timeout). A name already listed
    # on HomeData is skipped: one topic per (machine, name).
    seen = {p.name for p in cat.projects}
    for local in getattr(cfg, "local_projects_roots", ()) or ():
        local = Path(local)
        try:
            names = await homedata_io.run(
                list_local_projects, local, PROJECTS_EXCLUDE, timeout=cfg.projects_list_timeout_s
            )
        except homedata_io.DriveNotResponding:
            cat.notes.append(f"{local} did not answer within {cfg.projects_list_timeout_s:g} s; not listed.")
            continue
        except OSError as e:
            cat.notes.append(f"Could not list {local} ({type(e).__name__}).")
            continue
        for n in names:
            if n in seen:
                cat.notes.append(f"{n} in {local} has the same name as a HomeData project; not listed.")
                continue
            seen.add(n)
            cat.projects.append(ProjectRef("mini-worker", n, str(local / n)))
    for agent in MACHINES:
        if agent == "mini-worker":
            continue
        row = machine_listing(db, agent)
        if row is None:
            cat.notes.append(f"The {machine_label(agent)} has not reported its projects yet.")
            continue
        for n in json.loads(row["names"]):
            cat.projects.append(ProjectRef(agent, n, f"{row['root']}/{n}"))
    return cat


# ---- bindings -------------------------------------------------------------------------------------


def topic_key(ref: ProjectRef) -> str:
    return f"{TOPIC_PREFIX}{ref.machine}:{ref.name}"


def topic_title(ref: ProjectRef) -> str:
    return f"{ref.name} · {machine_label(ref.machine)}"[:120]


def binding_for(db, scope: str, chat_id: int, machine: str, name: str) -> sqlite3.Row | None:
    return db.one(
        "SELECT * FROM project_binding WHERE scope=? AND chat_id=? AND machine=? AND name=?",
        (scope, chat_id, machine, name),
    )


def binding_by_thread(db, scope: str, chat_id: int, thread_id: int | None) -> sqlite3.Row | None:
    if thread_id is None:
        return None
    return db.one(
        "SELECT * FROM project_binding WHERE scope=? AND chat_id=? AND message_thread_id=?",
        (scope, chat_id, thread_id),
    )


def bind_project(db, scope: str, chat_id: int, ref: ProjectRef, thread_id: int, actor: str) -> int:
    """Persist the binding and the topic row in one transaction. The topic's target is the owning
    machine, so the coordinator routes every message there to it (queued while it is offline)."""
    if ref.machine not in MACHINES or not valid_project_name(ref.name) or not ref.path.startswith("/"):
        raise ValueError("invalid project reference")
    key = topic_key(ref)
    with db.tx() as c:
        db.save_topic(chat_id, key, thread_id, topic_title(ref), ref.machine)
        cur = c.execute(
            "INSERT INTO project_binding (scope, machine, name, path, chat_id, message_thread_id,"
            " topic_key, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (scope, ref.machine, ref.name, ref.path, chat_id, thread_id, key, actor, db.now()),
        )
        db.audit(
            actor,
            "project.bind",
            "ok",
            entity=f"project_binding:{cur.lastrowid}",
            metadata={"machine": ref.machine, "name": ref.name, "thread": thread_id, "scope": scope},
        )
        return int(cur.lastrowid)


def unbind_project(db, binding: sqlite3.Row, actor: str, reason: str) -> None:
    """Drop a binding (and its topic row) whose Telegram topic no longer exists, so the next pick
    creates a fresh topic. Conversations and messages of the old thread are kept."""
    with db.tx() as c:
        c.execute("DELETE FROM project_binding WHERE binding_id=?", (binding["binding_id"],))
        c.execute(
            "DELETE FROM topic WHERE chat_id=? AND topic_key=? AND message_thread_id=?",
            (binding["chat_id"], binding["topic_key"], binding["message_thread_id"]),
        )
        db.audit(
            actor,
            "project.unbind",
            "ok",
            entity=f"project_binding:{binding['binding_id']}",
            metadata={
                "machine": binding["machine"],
                "name": binding["name"],
                "thread": binding["message_thread_id"],
                "reason": reason[:200],
            },
        )


def workdir_for_conversation(c: sqlite3.Connection, conv: sqlite3.Row | None, scope: str = DEFAULT_SCOPE):
    """The lease's `workdir` for a task in a project-bound topic, else None. Takes the open
    connection so it can run inside lease_next's transaction."""
    if conv is None or not str(conv["topic_key"] or "").startswith(TOPIC_PREFIX):
        return None
    b = c.execute(
        "SELECT * FROM project_binding WHERE scope=? AND chat_id=? AND message_thread_id=?",
        (scope, conv["chat_id"], conv["message_thread_id"]),
    ).fetchone()
    if b is None:
        return None
    return {"machine": b["machine"], "name": b["name"], "path": b["path"], "binding_id": b["binding_id"]}
