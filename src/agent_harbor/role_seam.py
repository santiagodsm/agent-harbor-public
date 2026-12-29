"""The one door from a shared package module to its worker-only code (CLAUDE.md Rule 1; integration
0117 I2 fix h).

Night 2026-10-29 packages keep both halves of a capability in one module (handoff section 4): the
coordinator half (ticks, leases, delivery, ops) and the worker half (the restricted model step,
helper and Mail store reads), which runs only inside a worker lease (worker/preview_runner ->
`<module>.preview_run`). The worker half needs worker modules (engine_email, engine_learn,
runner_claude, ...) and process-capable connectors. A static import of those from a module the
coordinator imports would put them on the coordinator side (tests/test_phase1_rule1.py).

So the worker half reaches them only through `worker_attr`, and the coordinator process refuses
it: coordinator/main.py calls `mark_coordinator()` at start, after which any `worker_attr` call
raises. Tests run both halves in one process (no mark), like the worker does.
"""

from __future__ import annotations

import importlib

_ROLE: dict[str, str | None] = {"role": None}


class WorkerOnly(RuntimeError):
    """A worker-only path was called in the coordinator process."""


def mark_coordinator() -> None:
    """coordinator/main.py, at start: from now on this process is the coordinator."""
    _ROLE["role"] = "coordinator"


def is_coordinator() -> bool:
    return _ROLE["role"] == "coordinator"


def worker_attr(module: str, name: str):
    """`module.name` for worker-only code. Raises WorkerOnly in the coordinator process."""
    if is_coordinator():
        raise WorkerOnly(f"Rule 1: {module}.{name} runs only in a worker")
    return getattr(importlib.import_module(module), name)


def worker_module(module: str):
    """The worker-only module itself (same guard)."""
    if is_coordinator():
        raise WorkerOnly(f"Rule 1: {module} runs only in a worker")
    return importlib.import_module(module)
