"""CLAUDE.md Rule 1, part 2: the coordinator never invokes Claude Code (or any model).

Static: starting from the coordinator-side entry points (config, db, gateway, coordinator packages,
including coordinator.main), every agent_harbor module they import, transitively and including
imports inside functions, is collected. None of them may import the worker package or anything
that can start a process. Exactly two process-capable modules are allowed, and the walk stops at
them:
- agent_harbor.merge_gate (any coordinator-side module): its single executable is harbor-merge
  (tests/test_phase3_review_merge.py checks that end to end);
- agent_harbor.volume_guard, only from agent_harbor.project_topics (the /projects catalog): a fixed
  `/usr/sbin/diskutil info -plist <mount>` command, run through homedata_io with a timeout. The
  /status backup line does not use it (it lists the backup folder through homedata_io only).
Dynamic: a full Phase 1 coordinator flow, plus /projects, runs with every process-spawning
primitive booby-trapped.
"""

from __future__ import annotations

import ast
import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from phase1_helpers import MINI_TOKEN, Harness

PKG = Path(__file__).resolve().parents[1] / "src" / "agent_harbor"
ENTRY_PACKAGES = ("config", "db", "gateway", "coordinator")
# process-capable module -> importers allowed to use it (None: any coordinator-side module)
ALLOWED_PROCESS_MODULES = {
    "agent_harbor.merge_gate": None,
    "agent_harbor.volume_guard": {"agent_harbor.project_topics"},
}
# Worker-package modules the coordinator side may import (night 1 integration, W1 ask.py): the
# stdlib-only redaction patterns of the audit hook, shared so both sides redact the same way. They
# are followed and scanned like coordinator code (no process primitives, no further worker import).
SHARED_WORKER_MODULES = {"agent_harbor.worker", "agent_harbor.worker.audit_hook"}


def _is_worker(mod: str) -> bool:
    if mod in SHARED_WORKER_MODULES or mod.startswith("agent_harbor.worker.audit_hook."):
        return False  # the shared module itself, or a name imported from it (`... import redact`)
    return mod.startswith("agent_harbor.worker")


def _module_file(mod: str) -> Path | None:
    if mod == "agent_harbor":
        return PKG / "__init__.py"
    rel = Path(*mod.split(".")[1:])
    for cand in (PKG / rel.with_suffix(".py"), PKG / rel / "__init__.py"):
        if cand.is_file():
            return cand
    return None


def _module_name(path: Path) -> str:
    rel = path.relative_to(PKG).with_suffix("")
    parts = [p for p in rel.parts if p != "__init__"]
    return ".".join(["agent_harbor", *parts])


def _imported_modules(path: Path) -> set[str]:
    """Every agent_harbor module named by an import anywhere in the file (incl. `from pkg import mod`)."""
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
        else:
            continue
        for n in names:
            if not n.startswith("agent_harbor"):
                continue
            parts = n.split(".")
            for i in range(1, len(parts) + 1):  # parent packages are imported too
                m = ".".join(parts[:i])
                if _module_file(m) is not None or _is_worker(m):
                    out.add(m)
    return out


def _walk() -> tuple[dict[str, Path], list[tuple[str, str]]]:
    """(reachable non-exempt modules -> file, [(importer, imported)] edges)."""
    entry = [PKG / "config.py"]
    for pkg in ENTRY_PACKAGES[1:]:
        entry += sorted((PKG / pkg).rglob("*.py"))
    todo = [_module_name(p) for p in entry]
    seen: dict[str, Path] = {}
    edges: list[tuple[str, str]] = []
    while todo:
        mod = todo.pop()
        if mod in seen:
            continue
        f = _module_file(mod)
        if f is None:
            continue
        seen[mod] = f
        for dep in sorted(_imported_modules(f)):
            edges.append((mod, dep))
            if dep in ALLOWED_PROCESS_MODULES or _is_worker(dep):
                continue  # checked via the edges; never scanned or followed
            todo.append(dep)
    return seen, edges


REACHABLE, EDGES = _walk()
COORDINATOR_SIDE = sorted(REACHABLE.values())
FORBIDDEN_MODULES = {"subprocess", "pty", "multiprocessing", "concurrent.futures.process", "shlex"}
FORBIDDEN_CALLS = {
    "system",
    "popen",
    "spawnl",
    "spawnv",
    "spawnve",
    "spawnlp",
    "spawnvp",
    "execv",
    "execve",
    "execvp",
    "execl",
    "execlp",
    "fork",
    "forkpty",
    "posix_spawn",
    "posix_spawnp",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "startfile",
}


def test_coordinator_side_walk_is_transitive():
    assert len(COORDINATOR_SIDE) >= 8
    for mod in (
        "agent_harbor.project_topics",
        "agent_harbor.homedata_io",
        "agent_harbor.netpolicy",
        "agent_harbor.agents",
        "agent_harbor.coordinator.main",
        "agent_harbor.gateway.projects_command",
    ):
        assert mod in REACHABLE, f"{mod} not reached from the coordinator side"
    for mod in ALLOWED_PROCESS_MODULES:
        assert mod not in REACHABLE  # exempt modules are never scanned as coordinator code


def test_coordinator_side_never_reaches_the_worker():
    bad = [(a, b) for a, b in EDGES if _is_worker(b)]
    assert not bad, f"coordinator side imports the worker: {bad}"


@pytest.mark.parametrize("path", COORDINATOR_SIDE, ids=lambda p: str(p.relative_to(PKG)))
def test_coordinator_code_has_no_process_spawning(path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name not in FORBIDDEN_MODULES, f"{path.name} imports {a.name}"
                assert not _is_worker(a.name), f"{path.name} imports the worker"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod not in FORBIDDEN_MODULES, f"{path.name} imports from {mod}"
            assert not _is_worker(mod), f"{path.name} imports the worker"
            if mod in SHARED_WORKER_MODULES and mod == "agent_harbor.worker":
                for a in node.names:  # `from agent_harbor.worker import x`: x must be shared too
                    assert not _is_worker(f"{mod}.{a.name}"), f"{path.name} imports the worker"
            for a in node.names:
                assert a.name not in FORBIDDEN_CALLS, f"{path.name} imports {mod}.{a.name}"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in FORBIDDEN_CALLS, f"{path.name} uses .{node.attr}"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            v = node.value.strip()
            assert not (v == "claude" or v.endswith("/claude") or v.startswith("claude -p")), (
                f"{path.name} names the claude executable: {v!r}"
            )


async def test_coordinator_flow_spawns_no_process(tmp_path, monkeypatch):
    def trap(*a, **k):
        raise AssertionError(f"coordinator tried to start a process: {a[:1]}")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, trap)
    for name in ("system", "popen", "posix_spawn", "posix_spawnp", "fork", "execv", "execve"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, trap)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", trap)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", trap)

    h = Harness(tmp_path)
    topics = await h.start()
    for cmd in ("/status", "/help", "/topics", "/history", "/context"):
        await h.send(cmd, thread_id=topics["mac_mini"])
    # /projects: the volume check (diskutil, the one allowed exception) is stubbed; the rest of
    # the catalog (HomeData listing via homedata_io, MacBook listing) must start nothing
    h.gw.projects.volume_check = lambda mount, uuid: mount
    await h.send("/projects", thread_id=topics["mac_mini"])
    assert "rojects" in h.bot.sent()[-1]["text"]
    await h.send("question", thread_id=topics["mac_mini"])
    mini = h.register(MINI_TOKEN)
    lease = mini.post("/v1/lease/next").json()["task"]
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={
            "fencing_token": lease["fencing_token"],
            "status": "completed",
            "result": "answer",
            "session_id": "s",
        },
    )
    assert r.status_code == 200
    h.service.maintenance()
    await h.gw.flush_outbox()
    assert h.bot.sent()[-1]["text"].endswith("answer")


def test_coordinator_reaches_processes_only_through_allowed_modules():
    """Of the agent_harbor modules that can start a process, the coordinator side imports only
    merge_gate (anyone) and volume_guard (project_topics only)."""
    used = set()
    for importer, dep in EDGES:
        if dep in ALLOWED_PROCESS_MODULES:
            allowed = ALLOWED_PROCESS_MODULES[dep]
            assert allowed is None or importer in allowed, f"{importer} imports {dep}"
            used.add(dep)
    assert "agent_harbor.merge_gate" in used  # the walk really sees the gate
