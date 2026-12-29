"""Bounded, time-limited access to the external drive (/Volumes/HomeData).

Incident 2026-10-26: a TCC prompt nobody could answer made every HomeData access hang until
reboot, and the coordinator froze because `/status` listed HomeData inside the asyncio loop.

Rules this module enforces for every HomeData access in coordinator/gateway code:

- The call runs in a separate daemon thread, never on the event loop, and the caller waits at
  most `timeout` seconds (`run` for async code, `run_sync` for threads/CLI code).
- A thread stuck in a hung syscall cannot be killed, so the damage is bounded instead: at most
  `MAX_INFLIGHT` HomeData calls may be outstanding (stuck ones count until they return). When all
  slots are taken, new calls fail at once with DriveNotResponding; nothing queues behind a hang,
  and the default asyncio executor (used for the database and other work) is never touched.
- Threads are daemon threads, so a stuck one never blocks process exit (launchd restarts work).

Callers turn DriveNotResponding into a plain "drive not responding" message; they never fall
back to the internal disk for storage (volume_guard stays fail closed).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Callable

MAX_INFLIGHT = 4
DEFAULT_TIMEOUT_S = 5.0

_slots = threading.BoundedSemaphore(MAX_INFLIGHT)
_lock = threading.Lock()
_inflight = 0


class DriveNotResponding(OSError):
    """The external drive did not answer in time, or earlier calls are still stuck on it."""


def inflight() -> int:
    """How many HomeData calls are outstanding right now (stuck ones included)."""
    return _inflight


def _release() -> None:
    global _inflight
    with _lock:
        _inflight -= 1
    _slots.release()


def submit(fn: Callable, *args, **kwargs) -> concurrent.futures.Future:
    """Start `fn(*args, **kwargs)` in its own daemon thread; the slot is freed only when the call
    really returns (or raises). Raises DriveNotResponding at once when every slot is taken."""
    global _inflight
    if not _slots.acquire(blocking=False):
        raise DriveNotResponding(
            f"external drive not responding ({MAX_INFLIGHT} earlier calls are still waiting on it)"
        )
    with _lock:
        _inflight += 1
    fut: concurrent.futures.Future = concurrent.futures.Future()

    def target() -> None:
        try:
            result = fn(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001 - handed to the waiter
            fut.set_exception(e)
        else:
            fut.set_result(result)
        finally:
            _release()

    fut.set_running_or_notify_cancel()
    try:
        threading.Thread(target=target, name="homedata-io", daemon=True).start()
    except BaseException:
        _release()
        raise
    return fut


async def run(fn: Callable, *args, timeout: float = DEFAULT_TIMEOUT_S, **kwargs):
    """Await `fn(*args)` from the event loop with a hard time limit. Never blocks the loop."""
    fut = submit(fn, *args, **kwargs)
    try:
        # shield: on timeout we stop waiting, but the (uncancellable) thread keeps its slot
        return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(fut)), timeout)
    except TimeoutError as e:
        raise DriveNotResponding(f"external drive did not answer within {timeout:g} s") from e


def run_sync(fn: Callable, *args, timeout: float = DEFAULT_TIMEOUT_S, **kwargs):
    """The same limit for code that is not async (CLI tools, worker threads)."""
    fut = submit(fn, *args, **kwargs)
    try:
        return fut.result(timeout)
    except concurrent.futures.TimeoutError as e:
        raise DriveNotResponding(f"external drive did not answer within {timeout:g} s") from e
