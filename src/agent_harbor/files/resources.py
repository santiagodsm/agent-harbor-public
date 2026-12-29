"""Resource gates before heavy steps (FP section 3.5): one heavy step at a time, and only while
memory pressure is normal, swap is under 2 GB and the internal disk has over 10 GB free.

Heavy steps are the lanes' processors (ffmpeg, transcriber calls; W9, W17). They wrap their work
in `ResourceGate.heavy()`. Fail closed: if the probe cannot read a value, the gate is closed.
The probe runs `sysctl` (a fixed, read-only system binary) with a timeout; the mini is never
asked to do more than read two counters.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

SYSCTL = "/usr/sbin/sysctl"


class ResourceBusy(RuntimeError):
    """The gate stayed closed for longer than the caller was willing to wait."""


@dataclass(frozen=True)
class Reading:
    pressure_level: int | None  # kern.memorystatus_vm_pressure_level: 1 normal, 2 warn, 4 critical
    swap_used_mb: float | None
    disk_free_gb: float | None


def _parse_swap_used(text: str) -> float | None:
    m = re.search(r"used\s*=\s*([0-9.]+)([MG])", text)
    if not m:
        return None
    v = float(m.group(1))
    return v * 1024 if m.group(2) == "G" else v


def system_probe(disk_path: Path) -> Reading:
    pressure = swap = None
    try:
        out = subprocess.run(
            [SYSCTL, "-n", "kern.memorystatus_vm_pressure_level", "vm.swapusage"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.splitlines()
        if out:
            pressure = int(out[0].strip())
        if len(out) > 1:
            swap = _parse_swap_used(out[1])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    try:
        free = shutil.disk_usage(disk_path).free / 1024**3
    except OSError:
        free = None
    return Reading(pressure, swap, free)


class ResourceGate:
    def __init__(
        self,
        disk_path: Path,
        *,
        swap_max_mb: float = 2048.0,
        disk_min_free_gb: float = 10.0,
        probe: Callable[[], Reading] | None = None,
    ):
        self.swap_max_mb = swap_max_mb
        self.disk_min_free_gb = disk_min_free_gb
        self.probe = probe or (lambda: system_probe(disk_path))
        self._heavy = threading.Lock()

    def check(self) -> tuple[bool, str]:
        r = self.probe()
        if r.pressure_level is None or r.swap_used_mb is None or r.disk_free_gb is None:
            return False, "resource probe failed"
        if r.pressure_level != 1:
            return False, f"memory pressure level {r.pressure_level}"
        if r.swap_used_mb >= self.swap_max_mb:
            return False, f"swap {r.swap_used_mb:.0f} MB"
        if r.disk_free_gb <= self.disk_min_free_gb:
            return False, f"internal disk free {r.disk_free_gb:.1f} GB"
        return True, "ok"

    @property
    def busy(self) -> bool:
        return self._heavy.locked()

    @contextmanager
    def heavy(self, max_wait_s: float = 600.0, poll_s: float = 5.0) -> Iterator[None]:
        """Hold the single heavy slot while the gates are open; ResourceBusy after max_wait_s."""
        deadline = time.monotonic() + max_wait_s
        if not self._heavy.acquire(timeout=max_wait_s):
            raise ResourceBusy("another heavy step is still running")
        try:
            while True:
                ok, why = self.check()
                if ok:
                    break
                if time.monotonic() >= deadline:
                    raise ResourceBusy(why)
                time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))
            yield
        finally:
            self._heavy.release()
