"""Model router (ARCHITECTURE.md §4.4, Phase 5). Pure decision logic in the coordinator.

The coordinator only DECIDES where a bounded task runs; the model work happens in a worker
(CLAUDE.md Rule 1). Rules, in order:

1. Only task kind ``local`` with a known capability class can ever go local. Chat, plan, dev,
   review and anything that writes are never routed to a local model.
2. A class is local-eligible for a model only if that model's recorded benchmark for the class
   (``model_router.json``, example numbers; run your own benchmark) meets the class threshold recorded in
   the same file: enough cases, accuracy, precision (correct among validator-accepted outputs)
   and p95 latency. No benchmark, no local route.
3. The model must be advertised as available right now by an online worker allowed to host it
   (worker capability ``local_models``; the worker applies its own memory and size guards again).
4. Otherwise the route is ``cloud`` (Claude through the normal worker runner).

Escalation (validator failure or a refused/failed local run -> one cloud attempt, both recorded)
is handled by the coordinator service when the local execution is reported.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from agent_harbor.local_tasks import CLASSES, PROMPT_VERSION

CONFIG_PATH = Path(__file__).with_name("model_router.json")
LOCAL, CLOUD = "local", "cloud"


@dataclass(frozen=True)
class Decision:
    route: str  # local | cloud
    model: str | None  # the local model id (None for cloud: the worker's configured Claude model)
    agent: str | None  # target worker for a local route; None = any worker that can chat
    reason: str

    def as_dict(self) -> dict:
        return {"route": self.route, "model": self.model, "agent": self.agent, "reason": self.reason}


def load_config(path: Path | None = None) -> dict:
    return json.loads((path or CONFIG_PATH).read_text())


def eligible(config: dict, model: dict, cls: str) -> tuple[bool, str]:
    th = (config.get("thresholds") or {}).get(cls)
    if not th:
        return False, f"no threshold recorded for class {cls}"
    if model.get("prompt_version") != PROMPT_VERSION:
        return False, f"{model['id']} was benchmarked on prompt version {model.get('prompt_version')}"
    b = (model.get("benchmark") or {}).get(cls)
    if not b:
        return False, f"{model['id']} has no benchmark for {cls}"
    checks = (
        ("n", "min_cases", lambda v, t: v >= t),
        ("accuracy", "min_accuracy", lambda v, t: v >= t),
        ("precision", "min_precision", lambda v, t: v >= t),
        ("p95_s", "max_p95_s", lambda v, t: v <= t),
    )
    for key, tkey, ok in checks:
        v, t = b.get(key), th.get(tkey)
        if t is None:
            continue
        if v is None or not ok(v, t):
            return False, f"{model['id']} {cls} {key}={v} fails {tkey}={t}"
    return True, f"{model['id']} {cls} accuracy {b.get('accuracy')} precision {b.get('precision')}"


class ModelRouter:
    def __init__(self, config: dict | None = None):
        self.config = config if config is not None else load_config()

    def never_local(self, kind: str) -> bool:
        return kind != "local" or kind in set(self.config.get("never_local_kinds") or ())

    def tested_classes(self) -> list[str]:
        """Classes with at least one model meeting the threshold (independent of who is online)."""
        out = []
        for cls in CLASSES:
            if any(eligible(self.config, m, cls)[0] for m in self.config.get("models") or ()):
                out.append(cls)
        return out

    def decide(self, kind: str, cls: str | None, workers: list[dict]) -> Decision:
        """workers: [{"agent_id", "online": bool, "capabilities": dict}] as the coordinator sees them."""
        if self.never_local(kind):
            return Decision(CLOUD, None, None, f"task kind {kind} is never routed to a local model")
        if cls not in CLASSES:
            return Decision(CLOUD, None, None, f"class {cls} is not a tested bounded class")
        reasons = []
        candidates = []
        for m in self.config.get("models") or ():
            ok, why = eligible(self.config, m, cls)
            if not ok:
                reasons.append(why)
                continue
            for w in workers:
                caps = w.get("capabilities") or {}
                if w["agent_id"] not in (m.get("agents") or ()):
                    continue
                if not w.get("online") or not caps.get("local"):
                    reasons.append(f"{m['id']}: {w['agent_id']} offline or local disabled")
                    continue
                if m["id"] not in (caps.get("local_models") or ()):
                    reasons.append(f"{m['id']}: not available on {w['agent_id']}")
                    continue
                b = m["benchmark"][cls]
                candidates.append(
                    ((-b["accuracy"], -b["precision"], b.get("p95_s") or 0), m["id"], w["agent_id"], why)
                )
        if not candidates:
            return Decision(CLOUD, None, None, "; ".join(reasons)[:500] or "no eligible local model")
        candidates.sort()
        _, model, agent, why = candidates[0]
        return Decision(LOCAL, model, agent, why)
