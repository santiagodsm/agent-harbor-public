"""Family Folder bridge, adapters to other packages of the 2026-11-15 night (task 0140 WP9).

Two interfaces were not published when WP9 was built; both are bound here, by name, so the
integration only has to fill one function each:

- WP4 (task 0133, "quiet"): delivery of what the folder says. Today: `attention.submit` with an
  urgency (the existing A7 policy decides push vs the daily digest, quiet hours and the push cap).
  If WP4 publishes `agent_harbor.awareness.attention.submit_routed(c, sig)` it is used instead.
- WP3 (task 0132, card binding + calendar de-duplication 3.6b): the ONE create path for calendar
  events and reminders, `agent_harbor.mac_upsert.upsert_event/upsert_reminder(helper, params,
  key=...)` (wired at integration 0138). Called in the worker with its HarborMac helper; the
  `harbor://action/<key>` URL marks the item as Harbor's, so a re-run updates instead of adding.
  When the upsert is off (switch `card_binding` false) or no helper is given, `upsert_*` answer
  {"status": "unavailable"}: the catch-up then writes nothing and stays pending (it never creates
  events on a side path).
"""

from __future__ import annotations

import logging

log = logging.getLogger("agent_harbor.family_folder.adapters")

HARBOR_URL = "harbor://action/"


def deliver(c, sig) -> tuple[int, bool]:
    """WP4 seam: one signal into the attention system (WP4 routes through the attention policy:
    push cap 4, quiet hours, the digest)."""
    from agent_harbor.awareness import attention as A

    fn = getattr(A, "submit_routed", None)
    if callable(fn):
        return fn(c, sig)
    return A.submit(c, sig)


# mac_upsert Outcome.state -> the catch-up's status words
_STATUS = {"created": "created", "updated": "updated", "unchanged": "existing", "linked": "existing"}


def upsert_available() -> bool:
    """WP3's upsert ships on the `card_binding` switch (engine.executor.upsert_on)."""
    try:
        from agent_harbor.awareness import switches as SW

        return SW.enabled("card_binding")
    except Exception:  # noqa: BLE001
        return False


def _settle(out) -> dict:
    st = _STATUS.get(out.state, "failed")
    res = {"status": st, "external_id": out.external_id, "owner": out.owner, "match": out.match}
    if st == "failed":
        res["why"] = str((out.data or {}).get("error") or f"exit {out.code}")[:200]
    return res


def upsert_event(
    *,
    key: str,
    title: str,
    start: str,
    end: str | None,
    all_day: bool,
    target: str,
    notes: str,
    helper=None,
    settings=None,
) -> dict:
    """WP3 seam (worker side). Returns {"status": created, updated, existing, unavailable or failed}."""
    if helper is None or not upsert_available():
        return {"status": "unavailable", "why": "calendar upsert off or no helper"}
    from agent_harbor import mac_upsert as U

    params = {"title": title, "start": start, "end": end or start, "target": target, "url": HARBOR_URL + key}
    if all_day:
        params["all-day"] = True
    if notes:
        params["notes"] = notes
    try:
        return _settle(U.upsert_event(helper, params, key=key))
    except Exception as e:  # noqa: BLE001 - one item fails, the rest of the catch-up goes on
        log.exception("family folder: event upsert failed")
        return {"status": "failed", "why": type(e).__name__}


def full_due(due: str) -> str:
    """Task 0141: harbor-mac takes YYYY-MM-DD or a full ISO date-time with seconds and offset; the
    catch-up plans "YYYY-MM-DDTHH:MM" (refused live 2026-11-16). That form gets the mini's zone."""
    import re
    from datetime import datetime

    s = str(due or "")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", s):
        return datetime.fromisoformat(s).astimezone().isoformat(timespec="seconds")
    return s


def upsert_reminder(
    *, key: str, title: str, due: str, target: str, notes: str, helper=None, settings=None
) -> dict:
    if helper is None or not upsert_available():
        return {"status": "unavailable", "why": "reminder upsert off or no helper"}
    from agent_harbor import mac_upsert as U

    params = {"title": title, "due": full_due(due), "target": target, "url": HARBOR_URL + key}
    if notes:
        params["notes"] = notes
    try:
        return _settle(U.upsert_reminder(helper, params, key=key))
    except Exception as e:  # noqa: BLE001
        log.exception("family folder: reminder upsert failed")
        return {"status": "failed", "why": type(e).__name__}
