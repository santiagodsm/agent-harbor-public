"""Start or reuse the browser host, and talk to it (the design notes-4.3; 0107).

`ensure(...)`, under a file lock (`<home>/run/browser/host.lock`, so two callers never launch two
browsers):
1. a live host for the same task, person and scope -> reuse it; a live host for anything else ->
   "busy until HH:MM" (one browser at a time on the mini);
2. the task's 60-minute cap (first start recorded in `task-<id>.first`) -> "browser time for this
   task is used up";
3. the memory gate (memory.gate) -> "not now: memory";
4. spawn `<python> -I -m agent_harbor.browser.host --spec <file>` with `start_new_session=True`,
   `PLAYWRIGHT_BROWSERS_PATH=<home>/browsers`, output to `<home>/logs/browser-host.log`; wait up
   to 35 s for its start result (ready, or the reason it did not start: "not now: no free port").
`call(home, req)` sends one JSON request over the unix socket with a hard timeout (60 s per op).
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from agent_harbor.browser import host as H
from agent_harbor.browser import memory, paths, profiles

LOCK_WAIT_S = 10.0
START_WAIT_S = 35.0  # launch 30 s + the port check


def pidfile(home: Path) -> Path:
    return paths.run_dir(home) / "host.pid"


def sockpath(home: Path) -> Path:
    return paths.run_dir(home) / "host.sock"


def read_pid(home: Path) -> dict | None:
    try:
        d = json.loads(pidfile(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and isinstance(d.get("pid"), int) else None


def alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


class _Lock:
    def __init__(self, home: Path, wait_s: float = LOCK_WAIT_S):
        self.path = paths.private_dir(paths.run_dir(home)) / "host.lock"
        self.wait_s = wait_s
        self.fd = -1

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        t0 = time.monotonic()
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() - t0 > self.wait_s:
                    os.close(self.fd)
                    raise TimeoutError("browser launch lock busy") from None
                time.sleep(0.1)

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


def _hhmm(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%H:%M")


def first_start(home: Path, task_id, now: float) -> float:
    if task_id is None:
        return now
    p = paths.run_dir(home) / f"task-{int(task_id)}.first"
    try:
        return float(p.read_text().strip())
    except (OSError, ValueError):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(f"{now:.0f}\n")
        return now


def spawn_host(spec_file: Path, home: Path) -> subprocess.Popen:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("HARBOR_ENGINE_TICKET", "ANTHROPIC_", "CLAUDE_"))
    }
    env["HARBOR_HOME"] = str(home)
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(paths.browsers_dir(home))
    env["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] = "1"
    logs = paths.private_dir(paths.logs_dir(home))
    fd = os.open(logs / "browser-host.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        return subprocess.Popen(
            [sys.executable, "-I", "-m", "agent_harbor.browser.host", "--spec", str(spec_file)],
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        os.close(fd)


def ensure(
    person: str,
    scope: str,
    task_id,
    *,
    throwaway: bool = False,
    caller: str = "",
    owner: str = "",
    home: Path | None = None,
    clock: Callable[[], float] = time.time,
    mem_probe: Callable[[], memory.Reading] = memory.probe,
    spawn: Callable[[Path, Path], subprocess.Popen] = spawn_host,
    start_wait_s: float = START_WAIT_S,
) -> tuple[bool, str, dict]:
    """(ok, text, info). info on success: the pid file contents."""
    home = Path(home) if home else paths.home()
    if paths.on_external_volume(home):
        return False, "refused: the app home is on an external volume", {}
    try:
        lock = _Lock(home)
        with lock:
            return _ensure_locked(
                person, scope, task_id, throwaway, caller, owner, home, clock, mem_probe, spawn, start_wait_s
            )
    except TimeoutError:
        return False, "busy: another browser is starting; try again in a minute", {"busy": True}


def _ensure_locked(
    person, scope, task_id, throwaway, caller, owner, home, clock, mem_probe, spawn, start_wait_s
):
    now = clock()
    info = read_pid(home)
    if info is not None and alive(info["pid"]):
        same = (info.get("task_id"), info.get("person"), info.get("scope")) == (task_id, person, scope)
        if same and bool(info.get("throwaway")) == bool(throwaway):
            return True, "browser running", info
        return (
            False,
            f"busy until {_hhmm(float(info.get('deadline') or now))}: the browser is in use by another task",
            {"busy": True, "until": info.get("deadline")},
        )
    if info is not None:  # stale pid file: the reaper's job, done here too
        for p in (pidfile(home), sockpath(home)):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
    first = first_start(home, task_id, now)
    if now - first >= H.ABSOLUTE_S:
        return False, "browser time for this task is used up (60 min)", {"used_up": True}
    ok, why = memory.gate(mem_probe())
    if not ok:
        return False, why, {"not_now": "memory"}
    try:
        if throwaway:
            key, pdir = profiles.new_throwaway(home)
        else:
            key = profiles.profile_key(person, scope)
            pdir = profiles.profile_dir(home, key)
    except ValueError as e:
        return False, f"refused: {e}", {}
    rdir = paths.private_dir(paths.run_dir(home))
    nonce = secrets.token_hex(8)
    result = rdir / f"start-{nonce}.json"
    spec = H.Spec(
        task_id=task_id,
        person=person,
        scope=scope,
        caller=caller or "browser",
        owner=owner or person,
        profile_key=key,
        profile_dir=str(pdir),
        throwaway=bool(throwaway),
        home=str(home),
        deadline=min(now + H.LIFE_S, first + H.ABSOLUTE_S),
        started=now,
        result_path=str(result),
    )
    spec_file = rdir / f"spec-{nonce}.json"
    H.write_json(spec_file, spec.__dict__)
    proc = spawn(spec_file, home)
    t0 = time.monotonic()
    try:
        while time.monotonic() - t0 < start_wait_s:
            if result.exists():
                try:
                    r = json.loads(result.read_text(encoding="utf-8"))
                except ValueError:
                    time.sleep(0.05)
                    continue
                if r.get("ok"):
                    return True, "browser started", read_pid(home) or {}
                return False, str(r.get("text") or "browser did not start"), dict(r.get("data") or {})
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if proc.poll() is None:
            proc.kill()
            return False, "browser did not start within 35 s", {}
        return False, f"browser host exited ({proc.returncode}) before it was ready", {}
    finally:
        for p in (result, spec_file):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        if throwaway and not (read_pid(home) or {}).get("throwaway"):
            profiles.remove_throwaway(home, pdir)


def call(home: Path, req: dict, timeout_s: float = H.OP_S) -> dict:
    """One request to the running host. Never raises."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout_s)
    try:
        s.connect(str(sockpath(home)))
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0])
        return r if isinstance(r, dict) else {"ok": False, "text": "bad answer from the browser host"}
    except TimeoutError:
        return {"ok": False, "text": f"the browser did not answer within {timeout_s:.0f} s"}
    except (OSError, ValueError) as e:
        return {
            "ok": False,
            "text": f"browser host not reachable ({type(e).__name__})",
            "data": {"gone": True},
        }
    finally:
        s.close()


class SocketBackend:
    """What api.py uses by default; tests swap in a fake with the same two methods."""

    def ensure(self, person, scope, task_id, *, throwaway, caller, owner):
        return ensure(person, scope, task_id, throwaway=throwaway, caller=caller, owner=owner)

    def call(self, req: dict, timeout_s: float = H.OP_S) -> dict:
        return call(paths.home(), req, timeout_s)

    def running(self) -> dict | None:
        info = read_pid(paths.home())
        return info if info is not None and alive(info["pid"]) else None
