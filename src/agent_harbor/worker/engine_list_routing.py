"""Worker step of list routing (task 0089 A2c, the design notes): one routed reminder.

The coordinator (awareness/list_routing.py) decided the list; this step only runs harbor-mac on
the mini, plain code, no model:
- op `write`: `rem create --title T --url harbor://action/<key> --target <role|slug> [--due D]`.
  The helper refuses a slug that is not in its targets file and finds an earlier copy by the URL
  (a retried step never adds the item twice).
- op `undo`: `rem complete --id <id>`. The helper touches only items carrying Shelly's harbor://
  URL, in its targets (extra lists included).
Every call has the 20 s timeout. The report carries ids and codes only, never the item text.
"""

from __future__ import annotations

import logging

from agent_harbor.awareness import access
from agent_harbor.worker import engine_email as E

log = logging.getLogger("agent_harbor.worker.engine_list_routing")

MODE = "list_routing"  # = awareness.list_routing.MODE
CALL_TIMEOUT_S = 20.0


def run_list_routing(cfg, task: dict, agent_label: str, tick=lambda: True, settings=None):
    """Entry point from worker/daemon.py. Never raises: every failure is a reported outcome."""
    eng = task.get("engine") if isinstance(task.get("engine"), dict) else {}
    s = settings or E.EngineSettings.from_env()
    rep: dict = {"mode": MODE, "op": eng.get("op"), "action_id": eng.get("action_id")}
    try:
        helper = E.HarborMac(s.helper, timeout_s=CALL_TIMEOUT_S)
        if eng.get("mode") != MODE or eng.get("op") not in ("write", "undo"):
            rep["effect"] = {"state": "failed", "error": "bad lease"}
            return E._result(False, rep, "list routing step without its lease data; refused")
        # task 0094 (A4b): the lease's verified settings (daemon `access.use`); a snapshot whose
        # hash does not match runs restricted, so this refuses too (fail closed). No snapshot or
        # no row = writes allowed, as before.
        if not access.current().write("reminders"):
            rep["effect"] = {"state": "failed", "error": "reminder writes are off"}
            why = "reminder writes are off (setting access.reminders.write); not written"
            return E._result(False, rep, why)
        if eng["op"] == "write":
            params = {"title": str(eng.get("title") or ""), "url": str(eng.get("url") or "")}
            params["target"] = str(eng.get("target") or "default")
            if eng.get("due"):
                params["due"] = str(eng["due"])
            from agent_harbor.engine import executor as X

            if X.upsert_on():  # task 0132 (WP3 3.6b): the one create path (read the list first)
                from agent_harbor import mac_upsert as U

                out = U.upsert_reminder(helper, params)
                res = X.HelperResult(0 if out.ok else (out.code or 1), out.data)
                rid = out.external_id
            else:
                res = helper.call("rem", "create", params)
                r0 = res.data.get("reminder") if isinstance(res.data.get("reminder"), dict) else {}
                rid, out = r0.get("id"), None
            eff = {"state": "done" if res.ok and rid else "failed", "code": res.code}
            if eff["state"] == "done":
                existing = bool(res.data.get("existing")) or (out is not None and out.state != "created")
                eff.update(external_id=str(rid), existing=existing)
                if out is not None:
                    eff.update(upsert=out.state, owner=out.owner)
        else:
            res = helper.call("rem", "complete", {"id": str(eng.get("external_id") or "")})
            eff = {"state": "done" if res.ok else "failed", "code": res.code}
        if not res.ok:
            eff["error"] = str(res.data.get("error") or f"exit {res.code}")[:200]
        rep["effect"] = eff
        ok = eff["state"] == "done"
        return E._result(ok, rep, None if ok else f"{eng['op']} failed: {eff.get('error')}")
    except Exception as e:  # noqa: BLE001 - a bug must become a failed run, not a dead worker
        log.exception("list routing step failed")
        rep["effect"] = {"state": "failed", "error": type(e).__name__}
        return E._result(False, rep, f"{type(e).__name__}: {e}"[:300])
