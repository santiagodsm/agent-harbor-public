"""Memory gate and RAM budget of the browser host (the design notes; task 0107).

Before launch (the PA 2.4 gate plus one more): memory pressure normal
(`kern.memorystatus_vm_pressure_level == 1`), swap under 2 GB, and at least 2 GB available
(free + inactive + speculative pages from `vm_stat`). Otherwise "not now: memory".

During the run the host sums the RSS of its whole process tree (the Playwright driver and every
Chromium process; Playwright may start Chromium in its own process group, so the tree is walked
by parent pid, not by group) every 5 s against the 1.5 GB budget. Only fixed, read-only system
binaries run here (sysctl, vm_stat, ps), each with a timeout; a reading that fails closes the gate.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from agent_harbor.browser.ports import Runner, run_cmd

SYSCTL = "/usr/sbin/sysctl"
VM_STAT = "/usr/bin/vm_stat"
PS = "/bin/ps"
TIMEOUT_S = 5.0

SWAP_MAX_MB = 2048.0
MIN_AVAILABLE_MB = 2048.0
BUDGET_KB = 1536 * 1024  # 1.5 GB for the whole Chromium tree
SAMPLE_S = 5.0
GRACE_S = 10.0  # over budget (or pressure warn) this long after the first measures: close
PRESSURE_NORMAL, PRESSURE_WARN, PRESSURE_CRITICAL = 1, 2, 4


@dataclass(frozen=True)
class Reading:
    pressure: int | None
    swap_mb: float | None
    available_mb: float | None


def _swap_mb(text: str) -> float | None:
    m = re.search(r"used\s*=\s*([0-9.]+)([MG])", text)
    if not m:
        return None
    v = float(m.group(1))
    return v * 1024 if m.group(2) == "G" else v


def _available_mb(vm: str) -> float | None:
    m = re.search(r"page size of (\d+) bytes", vm)
    if not m:
        return None
    size = int(m.group(1))
    pages = 0
    found = False
    for key in ("Pages free", "Pages inactive", "Pages speculative"):
        mm = re.search(re.escape(key) + r":\s+(\d+)", vm)
        if mm:
            pages += int(mm.group(1))
            found = True
    return pages * size / 1024 / 1024 if found else None


def probe(run: Runner = run_cmd) -> Reading:
    pressure = swap = avail = None
    rc, out = run([SYSCTL, "-n", "kern.memorystatus_vm_pressure_level", "vm.swapusage"], TIMEOUT_S)
    if rc == 0:
        lines = out.splitlines()
        try:
            pressure = int(lines[0].strip()) if lines else None
        except ValueError:
            pressure = None
        swap = _swap_mb(lines[1]) if len(lines) > 1 else None
    rc, out = run([VM_STAT], TIMEOUT_S)
    if rc == 0:
        avail = _available_mb(out)
    return Reading(pressure, swap, avail)


def gate(
    r: Reading, *, swap_max_mb: float = SWAP_MAX_MB, min_available_mb: float = MIN_AVAILABLE_MB
) -> tuple[bool, str]:
    """(ok, reason). Fail closed: an unreadable value closes the gate."""
    if r.pressure is None or r.swap_mb is None or r.available_mb is None:
        return False, "not now: memory (the memory reading failed)"
    if r.pressure != PRESSURE_NORMAL:
        return False, f"not now: memory (pressure level {r.pressure})"
    if r.swap_mb >= swap_max_mb:
        return False, f"not now: memory (swap {r.swap_mb / 1024:.1f} GB)"
    if r.available_mb < min_available_mb:
        return False, f"not now: memory ({r.available_mb / 1024:.1f} GB available)"
    return True, "ok"


def tree(root: int, run: Runner = run_cmd) -> list[tuple[int, int]] | None:
    """[(pid, rss_kb)] of root and every descendant; None when ps failed."""
    rc, out = run([PS, "-axo", "pid=,ppid=,rss="], TIMEOUT_S)
    if rc != 0:
        return None
    kids: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            continue
        pid, ppid, kb = (int(p) for p in parts)
        kids.setdefault(ppid, []).append(pid)
        rss[pid] = kb
    out_l: list[tuple[int, int]] = []
    todo, seen = [root], set()
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        seen.add(p)
        if p in rss:
            out_l.append((p, rss[p]))
        todo.extend(kids.get(p, []))
    return out_l


def tree_rss_kb(root: int, run: Runner = run_cmd, *, exclude_root: bool = True) -> int | None:
    t = tree(root, run)
    if t is None:
        return None
    return sum(kb for pid, kb in t if not (exclude_root and pid == root))


@dataclass
class Monitor:
    """The during-run decision (design 4.2), pure so tests drive it with a fake clock:
    over budget or pressure warn -> "shed" (stop the screencast, close extra tabs) once; still over
    after GRACE_S, or pressure critical -> "close"."""

    budget_kb: int = BUDGET_KB
    grace_s: float = GRACE_S
    over_since: float | None = None
    peak_kb: int = 0

    def step(self, now: float, rss_kb: int | None, pressure: int | None) -> str | None:
        if rss_kb is not None:
            self.peak_kb = max(self.peak_kb, rss_kb)
        if pressure == PRESSURE_CRITICAL:
            return "close"
        over = (rss_kb is not None and rss_kb > self.budget_kb) or pressure == PRESSURE_WARN
        if not over:
            self.over_since = None
            return None
        if self.over_since is None:
            self.over_since = now
            return "shed"
        if now - self.over_since >= self.grace_s:
            return "close"
        return None


def pressure_now(run: Runner = run_cmd) -> int | None:
    rc, out = run([SYSCTL, "-n", "kern.memorystatus_vm_pressure_level"], TIMEOUT_S)
    try:
        return int(out.strip()) if rc == 0 else None
    except ValueError:
        return None


ProbeFn = Callable[[], Reading]
