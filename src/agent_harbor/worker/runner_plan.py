"""All Agents planning step (task kind `plan`, Phase 4). Runs in a worker, never the coordinator.

Claude (conversation directory, `--json-schema`; full access like every session, see
worker/session.py) splits one request into at most a
few subtasks, each for one machine (mini-worker, macbook-worker, or any) with dependencies by
key. The worker reports the plan as `children`; the coordinator validates it again, creates the
child tasks and, when they have all finished, sends ONE combined Telegram reply.
"""

from __future__ import annotations

import json
import re

from agent_harbor.claude_result import session_error
from agent_harbor.worker import runner_claude
from agent_harbor.worker.context import build_context
from agent_harbor.worker.runner_claude import LEASE_LOST, RunResult, Tick, VersionMismatch
from agent_harbor.worker.settings import WorkerConfig

WORKERS = ("mini-worker", "macbook-worker", "any")
PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "subtasks"],
    "properties": {
        "summary": {"type": "string"},
        "subtasks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["key", "worker", "prompt", "depends_on"],
                "properties": {
                    "key": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,19}$"},
                    "worker": {"type": "string", "enum": list(WORKERS)},
                    "prompt": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}
_KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,19}")


def system_brief(task: dict, agent_label: str) -> str:
    return (
        f"You are the {agent_label} acting as PLANNER for the All Agents topic of Owner's Agent "
        "Harbor. Do not answer the request yourself. Split it into as many "
        "self-contained subtasks as the work needs, each run by one machine: mini-worker (the always-on "
        "Mac mini home server: its services, logs, files and network), macbook-worker (the MacBook Pro "
        "laptop: its own files and apps), or any. Each subtask is answered by a separate agent session "
        "on that machine; write each prompt so it can be answered without this conversation. Use "
        "depends_on (keys) only when a subtask needs another's result. If one machine is enough, "
        "return one subtask. Answer with the JSON plan only."
    )


def parse_plan(data: dict) -> tuple[list[dict] | None, str]:
    v = data.get("structured_output")
    if not isinstance(v, dict) and isinstance(data.get("result"), str):
        try:
            v = json.loads(data["result"])
        except ValueError:
            v = None
    if not isinstance(v, dict) or not isinstance(v.get("subtasks"), list):
        return None, ""
    out, keys = [], set()
    for st in v["subtasks"]:
        if not isinstance(st, dict):
            continue
        key, prompt, worker = st.get("key"), st.get("prompt"), st.get("worker", "any")
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key) or key in keys:
            continue
        if not isinstance(prompt, str) or not prompt.strip() or worker not in WORKERS:
            continue
        keys.add(key)
        deps = [d for d in st.get("depends_on") or [] if isinstance(d, str)]
        out.append({"key": key, "worker": worker, "prompt": prompt.strip()[:8000], "depends_on": deps})
    for st in out:  # drop dependencies on subtasks that were not kept
        st["depends_on"] = [d for d in st["depends_on"] if d in keys and d != st["key"]]
    summary = v.get("summary") if isinstance(v.get("summary"), str) else ""
    return (out or None), summary[:2000]


def run_plan_task(cfg: WorkerConfig, task: dict, agent_label: str, tick: Tick = lambda: True) -> RunResult:
    try:
        version = runner_claude.check_version(cfg)
    except VersionMismatch as e:
        return RunResult(False, None, str(e), None, None, None, None, None)
    cwd = runner_claude.conversation_dir(cfg, task["conversation_id"], task.get("conversation_reset"))
    ctx = build_context(task, budget_chars=cfg.context_budget_chars, resuming=False)
    brief = system_brief(task, agent_label) + "\n\n" + ctx.text
    cmd = runner_claude.build_command(cfg, task["prompt"], None, brief) + [
        "--json-schema",
        json.dumps(PLAN_SCHEMA, sort_keys=True),
    ]
    code, out, err = runner_claude._invoke(cfg, cmd, cwd, tick, task=task)
    if code == LEASE_LOST:
        return runner_claude._lease_lost_result(version)
    data = runner_claude._parse_output(out)
    if data is None or data.get("is_error") or code != 0:
        return RunResult(
            False,
            None,
            session_error("planning run", data, code, err)[:2000],
            None,
            None,
            None,
            None,
            version,
            context=ctx.report(),
        )
    children, summary = parse_plan(data)
    common = dict(
        session_id=None,  # planning never continues the conversation's session
        cost_usd=data.get("total_cost_usd"),
        num_turns=data.get("num_turns"),
        duration_ms=data.get("duration_ms"),
        claude_version=version,
        raw=data,
        context=ctx.report(),
    )
    if not children:
        return RunResult(False, None, "the planner returned no usable plan", **common)
    return RunResult(True, summary or f"{len(children)} subtask(s)", None, children=children, **common)
