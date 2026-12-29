"""Bounded `local` tasks (Phase 5): one capability class, run where the router decided.

The lease carries ``local = {class, route, model}`` and the task prompt is the JSON payload
(``{"class": ..., "payload": {...}}``). Route ``local``: the worker's own guards (allowlist, size,
memory) run again, the model answers through agent_harbor.worker.local_runtime, and the answer is
checked by the class validator (agent_harbor.local_tasks). Route ``cloud``: Claude answers the
same prompt with ``--json-schema`` and the same validator checks it.

Any failure (guard refusal, runtime error, validator failure) is reported as a failed execution
with the validation outcome; the coordinator then escalates a failed local attempt to one cloud
attempt. Nothing here writes anywhere except the conversation directory Claude Code uses.
"""

from __future__ import annotations

import json

from agent_harbor import local_tasks
from agent_harbor.claude_result import session_error
from agent_harbor.worker import runner_claude
from agent_harbor.worker.local_runtime import LocalRuntime, LocalUnavailable
from agent_harbor.worker.runner_claude import LEASE_LOST, RunResult, Tick, VersionMismatch
from agent_harbor.worker.settings import WorkerConfig


def _fail(error: str, local: dict, model: str | None, **kw) -> RunResult:
    fields = dict(session_id=None, cost_usd=None, num_turns=None, duration_ms=None, claude_version=None)
    fields["claude_version"] = kw.pop("version", None)
    fields.update(kw)
    return RunResult(False, None, error[:2000], local=local, model=model, **fields)


def parse_task(task: dict) -> tuple[str, dict]:
    spec = json.loads(task["prompt"])
    cls, payload = spec.get("class"), spec.get("payload")
    local_tasks.check_payload(cls, payload)
    return cls, payload


def run_local_task(
    cfg: WorkerConfig,
    task: dict,
    agent_label: str,
    tick: Tick = lambda: True,
    runtime: LocalRuntime | None = None,
) -> RunResult:
    route_info = task.get("local") or {}
    route = route_info.get("route")
    try:
        cls, payload = parse_task(task)
    except (ValueError, TypeError, local_tasks.PayloadError) as e:
        return _fail(f"invalid local task payload: {e}", {"route": route, "class": None}, None)
    if route == "local":
        return _run_local(cfg, task, cls, payload, route_info.get("model"), runtime, tick)
    if route == "cloud":
        return _run_cloud(cfg, task, cls, payload, agent_label, tick)
    return _fail(f"unknown route {route!r}", {"route": route, "class": cls}, None)


def _run_local(cfg, task, cls, payload, model, runtime, tick) -> RunResult:
    info: dict = {"route": "local", "class": cls, "model": model, "backend": cfg.local.backend}
    if runtime is None or not cfg.local.enabled or not model:
        info["guard"] = {"ok": False, "reason": "local models are not enabled on this worker"}
        return _fail("local run refused: local models are not enabled on this worker", info, model)
    guard = runtime.guard(model)
    info["guard"] = guard.as_dict()
    if not guard.ok:
        return _fail(f"local run refused by guard: {guard.reason}", info, model)
    if tick() is False:
        return RunResult(False, None, None, None, None, None, None, None, lease_lost=True)
    try:
        res = runtime.chat(model, local_tasks.messages(cls, payload))
    except LocalUnavailable as e:
        info["error"] = str(e)[:500]
        return _fail(f"local runtime failed: {e}", info, model)
    finally:
        runtime.unload(model)  # ollama: leave memory now (keep_alive is short anyway)
    info.update(
        latency_ms=res.latency_ms, prompt_tokens=res.prompt_tokens, completion_tokens=res.completion_tokens
    )
    if tick() is False:
        return RunResult(False, None, None, None, None, None, None, None, lease_lost=True)
    val = local_tasks.validate(cls, payload, res.text)
    info["validation"] = val.as_dict()
    if not val.ok:
        info["answer_excerpt"] = res.text[:500]
        return _fail(
            "local output failed validation: " + "; ".join(val.reasons[:5]),
            info,
            model,
            duration_ms=res.latency_ms,
        )
    return RunResult(
        True,
        local_tasks.render(cls, val.value),
        None,
        None,
        0.0,
        None,
        res.latency_ms,
        None,
        local=info,
        model=model,
        raw={"answer": val.value},
    )


def _run_cloud(cfg, task, cls, payload, agent_label, tick) -> RunResult:
    info: dict = {"route": "cloud", "class": cls, "model": cfg.model}
    try:
        version = runner_claude.check_version(cfg)
    except VersionMismatch as e:
        return _fail(str(e), info, cfg.model)
    cwd = runner_claude.conversation_dir(cfg, task["conversation_id"], task.get("conversation_reset"))
    brief = (
        f"You are the {agent_label} of Owner's Agent Harbor answering one bounded "
        f"{cls} task. Use only the input in the prompt; do not use tools. " + local_tasks.SYSTEM
    )
    cmd = runner_claude.build_command(cfg, local_tasks.instructions(cls, payload), None, brief) + [
        "--json-schema",
        json.dumps(local_tasks.schema(cls, payload), sort_keys=True),
    ]
    code, out, err = runner_claude._invoke(cfg, cmd, cwd, tick, task=task)
    if code == LEASE_LOST:
        return runner_claude._lease_lost_result(version)
    data = runner_claude._parse_output(out)
    if data is None or data.get("is_error") or code != 0:
        return _fail(session_error("cloud run", data, code, err), info, cfg.model, version=version)
    answer = data.get("structured_output") or data.get("result")
    val = local_tasks.validate(cls, payload, answer)
    info["validation"] = val.as_dict()
    common = dict(
        session_id=None,
        cost_usd=data.get("total_cost_usd"),
        num_turns=data.get("num_turns"),
        duration_ms=data.get("duration_ms"),
        claude_version=version,
        local=info,
        model=cfg.model,
    )
    if not val.ok:
        return RunResult(
            False, None, "cloud output failed validation: " + "; ".join(val.reasons[:5]), **common
        )
    return RunResult(True, local_tasks.render(cls, val.value), None, raw={"answer": val.value}, **common)
