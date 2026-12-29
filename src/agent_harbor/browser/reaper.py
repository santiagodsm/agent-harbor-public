"""The worker's browser reaper (the design notes, 9; task 0107 B1).

Runs at worker start and after every execution (worker/daemon.py). A host is killed when:
- its pid file is past the deadline,
- the execution that just ended was its task and the task is not parked on a live takeover
  (also how the browser closes "automatically at task end"),
- at worker start, unless it is parked on a live takeover (`parked_until` in the future, B2).
Kill: SIGTERM to the host and every descendant, SIGKILL to what is left after 5 s; the socket and
pid file are removed, a throwaway profile is deleted. Also: throwaway profiles no live host owns,
`task-*.first` markers older than a day and screenshots older than `browser.shots_keep_days`
(default 7) are deleted. Cheap when nothing runs (one stat). Never raises.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import time
from collections.abc import Callable
from pathlib import Path

from agent_harbor.browser import launcher, memory, paths, profiles

log = logging.getLogger("agent_harbor.browser.reaper")

TERM_GRACE_S = 5.0
SHOTS_KEEP_DAYS = 7


def _kill_tree(pid: int, *, kill: Callable[[int, int], None], tree_fn, sleep, alive) -> None:
    pids = [p for p, _ in (tree_fn(pid) or [(pid, 0)])]
    if pid not in pids:
        pids.insert(0, pid)
    for p in pids:
        try:
            kill(p, signal.SIGTERM)
        except OSError:
            pass
    t0 = time.monotonic()
    while time.monotonic() - t0 < TERM_GRACE_S and any(alive(p) for p in pids):
        sleep(0.2)
    for p in pids:
        if alive(p):
            try:
                kill(p, signal.SIGKILL)
            except OSError:
                pass


def reap(
    home: Path | None = None,
    *,
    finished_task=None,
    parked: bool = False,
    at_start: bool = False,
    now: float | None = None,
    kill=os.kill,
    tree_fn=memory.tree,
    sleep=time.sleep,
    alive=launcher.alive,
    shots_keep_days: int = SHOTS_KEEP_DAYS,
) -> list[str]:
    """What was done, one line each."""
    out: list[str] = []
    try:
        home = Path(home) if home else paths.home()
        rdir = paths.run_dir(home)
        if not rdir.is_dir():
            return out
        now = time.time() if now is None else now
        info = launcher.read_pid(home)
        live_throwaway = None
        if info is not None:
            pid = int(info["pid"])
            why = None
            if not alive(pid):
                why = "stale pid file"
            elif now >= float(info.get("deadline") or 0):
                why = "deadline"
            else:
                parked_live = info.get("parked_until") is not None and now < float(info["parked_until"])
                if (
                    finished_task is not None
                    and info.get("task_id") == finished_task
                    and not (parked and parked_live)
                ):
                    why = "task ended"
                elif at_start and not parked_live:
                    why = "worker start"
            if why is not None:
                if alive(pid):
                    _kill_tree(pid, kill=kill, tree_fn=tree_fn, sleep=sleep, alive=alive)
                for p in (launcher.pidfile(home), launcher.sockpath(home)):
                    try:
                        p.unlink()
                    except FileNotFoundError:
                        pass
                if info.get("throwaway") and info.get("profile_dir"):
                    profiles.remove_throwaway(home, Path(info["profile_dir"]))
                out.append(f"browser host {pid} (task {info.get('task_id')}) closed: {why}")
            elif info.get("throwaway"):
                live_throwaway = Path(str(info.get("profile_dir")))
        tdir = paths.throwaway_dir(home)
        if tdir.is_dir():
            for d in tdir.iterdir():
                if live_throwaway is not None and d.resolve() == live_throwaway.resolve():
                    continue
                if d.is_dir() and not d.is_symlink() and profiles.remove_throwaway(home, d):
                    out.append(f"leftover throwaway profile {d.name} deleted")
        for f in rdir.glob("task-*.first"):
            try:
                if now - f.stat().st_mtime > 86400:
                    f.unlink()
            except OSError:
                pass
        out += prune_shots(home, now=now, keep_days=shots_keep_days)
    except Exception as e:  # noqa: BLE001 - the reaper never breaks the worker
        log.warning("browser reaper: %s", e)
    for line in out:
        log.info("%s", line)
    return out


def prune_shots(home: Path, *, now: float, keep_days: int = SHOTS_KEEP_DAYS) -> list[str]:
    base = paths.shots_dir(home)
    out: list[str] = []
    if not base.is_dir():
        return out
    cutoff = now - max(1, min(7, int(keep_days))) * 86400
    for person in base.iterdir():
        if not person.is_dir() or person.is_symlink():
            continue
        for task in person.iterdir():
            if not task.is_dir() or task.is_symlink():
                continue
            try:
                newest = max((f.stat().st_mtime for f in task.iterdir()), default=task.stat().st_mtime)
            except OSError:
                continue
            if newest < cutoff:
                shutil.rmtree(task, ignore_errors=True)
                out.append(f"screenshots of {person.name}/{task.name} deleted (older than {keep_days} days)")
    return out
