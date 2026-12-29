"""Worker side of `agent-harbor awareness preview` (task 0077 P1; handoff section 11).

Called from worker/engine_email.run_engine_task for a lease with engine mode "preview". Looks up
the kind's owner module (awareness/preview.py registry) and calls its `preview_run(cfg, eng,
tick)`; an unfilled kind answers "not available yet". The model in the lease is checked against
the policy again before any Claude run (awareness/models.check_lease_model). Never raises.
"""

from __future__ import annotations

import logging

from agent_harbor.awareness import models as M
from agent_harbor.awareness import preview as PV

log = logging.getLogger("agent_harbor.worker.preview_runner")


def run_preview(cfg, eng: dict, tick=lambda: True) -> dict:
    """Returns the report dict (engine_email wraps it in the RunResult)."""
    name = str(eng.get("kind") or "")
    rep = {"mode": "preview", "kind": name, "deliver": eng.get("deliver") or PV.DELIVER, "model_run": False}
    k = PV.get(name)
    mod = PV.owner_module(k) if k is not None else None
    fn = getattr(mod, "preview_run", None) if mod is not None else None
    if k is None or not PV.filled(name) or not callable(fn):
        rep["text"] = PV.not_available_text(name or "?")
        return rep
    eng = dict(eng)
    if k.role is not None:
        eng["model"] = M.check_lease_model(eng.get("model"), k.role)  # second layer (design 8A.2)
    out = fn(cfg, eng, tick)
    if not isinstance(out, dict):
        rep["text"] = f"{name} preview returned nothing"
        return rep
    rep["text"] = str(out.get("text") or "")
    rep["model_run"] = out.get("model_run") is True
    if out.get("model") is not None:
        rep["model"] = M.check_lease_model(out.get("model"), k.role or "chat")
    if isinstance(out.get("cost_usd"), (int, float)) and not isinstance(out.get("cost_usd"), bool):
        rep["cost_usd"] = float(out["cost_usd"])
    return rep
