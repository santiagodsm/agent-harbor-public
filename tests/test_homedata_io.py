"""WP1 (incident 2026-10-26): HomeData access never blocks the event loop and a hang is bounded."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time

import pytest

from agent_harbor import homedata_io
from agent_harbor.coordinator import local_ops


@pytest.fixture
def gate():
    """A 'drive' that hangs until released (a stuck syscall stand-in)."""
    ev = threading.Event()
    yield ev
    ev.set()  # free every stuck thread so other tests get their slots back
    deadline = time.monotonic() + 5
    while homedata_io.inflight() and time.monotonic() < deadline:
        time.sleep(0.01)


def test_run_returns_result_and_propagates_errors():
    assert asyncio.run(homedata_io.run(lambda: 42, timeout=1)) == 42
    with pytest.raises(ZeroDivisionError):
        asyncio.run(homedata_io.run(lambda: 1 / 0, timeout=1))
    assert homedata_io.run_sync(lambda x: x + 1, 1, timeout=1) == 2
    assert homedata_io.inflight() == 0


def test_hang_times_out_without_blocking_the_loop(gate):
    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        t = asyncio.create_task(ticker())
        start = time.monotonic()
        with pytest.raises(homedata_io.DriveNotResponding):
            await homedata_io.run(gate.wait, timeout=0.3)
        elapsed = time.monotonic() - start
        t.cancel()
        return ticks, elapsed

    ticks, elapsed = asyncio.run(main())
    assert elapsed < 2 and ticks >= 10  # the loop kept running while the call hung
    assert homedata_io.inflight() == 1  # the stuck thread still holds its slot


def test_stuck_calls_are_bounded_and_fail_fast(gate):
    for _ in range(homedata_io.MAX_INFLIGHT):
        with pytest.raises(homedata_io.DriveNotResponding):
            homedata_io.run_sync(gate.wait, timeout=0.05)
    n = threading.active_count()
    start = time.monotonic()
    with pytest.raises(homedata_io.DriveNotResponding, match="still waiting"):
        homedata_io.run_sync(lambda: 1, timeout=5)
    assert time.monotonic() - start < 0.5 and threading.active_count() == n  # no new thread
    gate.set()
    deadline = time.monotonic() + 5
    while homedata_io.inflight() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert homedata_io.run_sync(lambda: "back", timeout=1) == "back"  # recovers once unstuck


def test_status_backup_line_reports_drive_not_responding_and_uses_outbox(gate, tmp_path, monkeypatch):
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    (outbox / "agent-harbor-20261026-0315.tgz.enc").write_text("x")

    @dataclasses.dataclass
    class Cfg:
        backup_staging: object = tmp_path / "homedata"
        outbox_dir: object = outbox
        homedata_timeout_s: float = 0.2

    class Coord:
        cfg = Cfg()
        db = None

    real = local_ops.newest_backup

    def hanging(path, now):
        if path == Coord.cfg.backup_staging:
            gate.wait()
        return real(path, now)

    monkeypatch.setattr(local_ops, "newest_backup", hanging)
    ops = local_ops.LocalOps(Coord(), router=object())
    line = asyncio.run(ops.backup_status_line())
    assert "external drive not responding (ALERT)" in line
    assert "agent-harbor-20261026-0315.tgz.enc" in line
