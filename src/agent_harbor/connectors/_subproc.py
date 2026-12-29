"""Run one connector operation in a child Python process with a hard time limit.

Why a process and not a thread (homedata_io uses threads): Mail's store and the Drive for desktop
folder can hang for reasons outside our control (a TCC prompt nobody can answer, a streaming file
that never downloads while offline). A process can be killed when its time is up; a thread stuck
in a syscall cannot. The pattern otherwise follows `agent_harbor.homedata_io`:

- the caller waits at most `timeout` seconds, then the child is killed;
- a child stuck in an uninterruptible syscall may survive SIGKILL until the syscall returns, so it
  is reaped by a daemon thread and keeps its slot until then; at most `MAX_INFLIGHT` children may be
  outstanding, and new calls fail at once when all slots are taken (nothing queues behind a hang);
- the child is the same interpreter (`sys.executable`, the worker's pinned Python, which holds Full
  Disk Access) started with `-I` (no cwd, PYTHONPATH or user site on its path).

Protocol: the request is one JSON object on stdin; the child prints one JSON object on stdout,
`{"ok": true, "result": ...}` or `{"ok": false, "error": "<code>", "detail": "<text>"}`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable

MAX_INFLIGHT = 4

_slots = threading.BoundedSemaphore(MAX_INFLIGHT)
_lock = threading.Lock()
_inflight = 0


class ConnectorError(RuntimeError):
    """Base for connector failures. `code` is a short machine-readable reason."""

    code = "error"

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class ConnectorTimeout(ConnectorError):
    """The child did not answer in time (or earlier children are still stuck)."""

    code = "timeout"


def inflight() -> int:
    """How many connector children are outstanding right now (stuck ones included)."""
    return _inflight


def _release() -> None:
    global _inflight
    with _lock:
        _inflight -= 1
    _slots.release()


def _reap(proc: subprocess.Popen) -> None:
    """Wait for a killed child in the background, then free its slot."""
    try:
        proc.communicate()
    except Exception:  # noqa: BLE001 - best effort; the slot is freed below either way
        pass
    finally:
        _release()


def run_child(module: str, request: dict, timeout: float) -> dict:
    """Run `python -I -m <module>` with `request` on stdin; return the decoded reply object.

    Raises ConnectorTimeout when the time is up or every slot is held by a stuck child, and
    ConnectorError when the child crashed or printed something that is not the protocol."""
    global _inflight
    if not _slots.acquire(blocking=False):
        raise ConnectorTimeout(
            f"connector not responding ({MAX_INFLIGHT} earlier calls are still waiting)"
        )
    with _lock:
        _inflight += 1
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-m", module],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # a kill never reaches our own process group
        )
    except BaseException:
        _release()
        raise
    try:
        out, err = proc.communicate(json.dumps(request).encode(), timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        # Do not wait here: a child in an uninterruptible syscall would block us too.
        threading.Thread(target=_reap, args=(proc,), name="connector-reap", daemon=True).start()
        raise ConnectorTimeout(f"no answer within {timeout:g} s") from None
    except BaseException:
        proc.kill()
        threading.Thread(target=_reap, args=(proc,), name="connector-reap", daemon=True).start()
        raise
    _release()
    try:
        reply = json.loads(out.decode() or "null")
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or "ok" not in reply:
        tail = err.decode(errors="replace").strip().splitlines()[-1:] or ["no output"]
        raise ConnectorError(f"connector child failed (exit {proc.returncode}): {tail[0][:300]}")
    return reply


def child_main(handlers: dict[str, Callable[[dict], object]], errors: tuple = ()) -> None:
    """Entry point inside the child: read the request, dispatch on `op`, print one reply.

    `errors` lists exception classes whose `code` and message are passed through as is; anything
    else becomes code "internal" with the exception type only (no tracebacks or data on stdout)."""
    try:
        request = json.loads(sys.stdin.buffer.read().decode() or "{}")
        handler = handlers.get(request.get("op", ""))
        if handler is None:
            raise ConnectorError(f"unknown op {request.get('op')!r}", "bad_request")
        reply = {"ok": True, "result": handler(request)}
    except errors + (ConnectorError,) as e:
        reply = {"ok": False, "error": getattr(e, "code", "error"), "detail": str(e)[:500]}
    except Exception as e:  # noqa: BLE001 - reported, never raised past the protocol
        traceback.print_exc(file=sys.stderr)
        reply = {"ok": False, "error": "internal", "detail": type(e).__name__}
    sys.stdout.write(json.dumps(reply))
    sys.stdout.flush()
