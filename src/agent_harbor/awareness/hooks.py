"""Hook points in Coordinator.maintenance for the awareness packages (task 0077 P1).

`Coordinator.maintenance` (every 15 s) calls `HookRunner.run(co)`. Each hook is a function in its
owning module, `fn(co, now)`, a no-op until that package fills it, gated by its kill switch. A
hook must be quick and plain code (CLAUDE.md Rule 1: no model, no process; a model step is
ENQUEUED as a worker task). A hook that raises is logged and retried at its next slot; it never
breaks maintenance.

    name             owner (package)          function             when               switch
    memory_prune     awareness.memory (A1)    prune_hourly         every 3600 s       (none: code expiry)
    memory_backfill  awareness.memory (A1)    backfill_tick        every 60 s         memory_backfill
    consolidate      awareness.learn (A6)     consolidate_nightly  daily 03:30 local  consolidate
    attention_tick   awareness.attention (A7) tick                 every 60 s         attention_delivery
    summaries        awareness.summaries (A7) tick                 every 60 s         summaries
    calendar_watch   awareness.calendar (A8)  calendar_watch_tick  every 300 s        calendar_watch
    reminders_watch  awareness.calendar (A8)  reminders_watch_tick every 300 s        reminders_watch
    data_map         awareness.data_map (A2b) data_map_tick        every 60 s         data_map
    learn            awareness.learn (A6)     learn_tick           every 60 s         learn
    learn_expire     awareness.learn (A6)     expire_hourly        every 3600 s       (none: code expiry)
    trackers         awareness.trackers (A9)  trackers_tick        every 300 s        trackers
    list_routing     awareness.list_routing   tick                 every 60 s         (A2c: in the module)

Task 0099 (N0, the 2026-10-29 night): slots for the new packages, each a no-op until filled.
    attention_producers awareness.attention   run_producers        every 60 s         (per producer)
    replan           replan (F2)              tick                 every 60 s         replan
    job_repair_sweep job_repair (F3)          sweep                every 300 s        job_repair
    messages_probe   messages_watch (M1)      probe_tick           every 180 s        messages_watch
    messages         messages (M2)            tick                 every 60 s         messages_watch
    messages_send_guard messages_send (M4)    guard_tick           every 60 s         (none: acts when off)
    school           school (S1)              daily_tick           daily 15:30 local  school
    travel_scan      travel (S2)              scan_tick            daily 05:00 local  travel
    travel           travel (S2)              tick                 every 900 s        travel
    family_folder    family_folder (WP9 0140) tick                 every 60 s         family_folder
    subscriptions_scan subscriptions (S3)     scan_tick            daily 05:00 local  subscriptions
    login_probe      login_outage (0127)      probe_tick           every 300 s        (none: outage only)
    quiet            quiet (0133 WP4)         tick                 every 300 s        quiet_system
    tidy             tidy (0141)              tick                 every 900 s        self_tidy

Last runs are kept in `<app home>/run/awareness-hooks.json` (0600, written only when a hook ran),
so a restart does not run the 03:30 job twice and `agent-harbor awareness status` can show them.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_harbor.awareness import switches as SW

log = logging.getLogger("agent_harbor.awareness.hooks")

STATE_FILE = "awareness-hooks.json"
_AW = "agent_harbor.awareness."
_AH = "agent_harbor."


@dataclass(frozen=True)
class Hook:
    name: str
    module: str
    func: str
    switch: str | None
    every_s: int | None = None
    daily_at: str | None = None  # "HH:MM" local


HOOKS: tuple[Hook, ...] = (
    Hook("memory_prune", _AW + "memory", "prune_hourly", None, every_s=3600),
    Hook("memory_backfill", _AW + "memory", "backfill_tick", "memory_backfill", every_s=60),  # A1
    Hook("consolidate", _AW + "learn", "consolidate_nightly", "consolidate", daily_at="03:30"),
    Hook("attention_tick", _AW + "attention", "tick", "attention_delivery", every_s=60),
    Hook("summaries", _AW + "summaries", "tick", "summaries", every_s=60),
    Hook("calendar_watch", _AW + "calendar", "calendar_watch_tick", "calendar_watch", every_s=300),
    Hook("reminders_watch", _AW + "calendar", "reminders_watch_tick", "reminders_watch", every_s=300),
    Hook("instructions_migrate", _AW + "instructions", "migrate_hourly", None, every_s=3600),  # A3 0080
    Hook("settings_expire", _AW + "settings", "expire_hourly", None, every_s=3600),  # A4a: 24 h
    Hook("data_map", _AW + "data_map", "data_map_tick", "data_map", every_s=60),  # task 0082 (A2b)
    Hook("learn", _AW + "learn", "learn_tick", "learn", every_s=60),  # task 0087 (A6)
    Hook("learn_expire", _AW + "learn", "expire_hourly", None, every_s=3600),  # A6: 30-day expiry
    Hook("trackers", _AW + "trackers", "trackers_tick", "trackers", every_s=300),  # task 0088 (A9)
    # task 0089 (A2c): no switch here on purpose: with `list_routing` off the tick only removes a
    # stale `extra` section under an old helper (rollback safety); the module checks the switch
    Hook("list_routing", _AW + "list_routing", "tick", None, every_s=60),
    # task 0099 (N0): the 2026-10-29 night. No switch on attention_producers: each producer is
    # gated by its own switch inside run_producers.
    Hook("attention_producers", _AW + "attention", "run_producers", None, every_s=60),
    Hook("replan", _AH + "replan", "tick", "replan", every_s=60),  # F2
    Hook("job_repair_sweep", _AH + "job_repair", "sweep", "job_repair", every_s=300),  # F3
    Hook("messages_probe", _AH + "messages_watch", "probe_tick", "messages_watch", every_s=180),  # M1
    Hook("messages", _AH + "messages", "tick", "messages_watch", every_s=60),  # M2
    # review r2 should-fix 3: no switch on purpose (it acts when the messages_send switch is off)
    Hook("messages_send_guard", _AH + "messages_send", "guard_tick", None, every_s=60),
    Hook("school", _AH + "school", "daily_tick", "school", daily_at="15:30"),  # S1
    Hook("travel_scan", _AH + "travel", "scan_tick", "travel", daily_at="05:00"),  # S2
    Hook("travel", _AH + "travel", "tick", "travel", every_s=900),  # S2
    Hook("family_folder", _AH + "family_folder", "tick", "family_folder", every_s=60),  # 0140 WP9
    Hook("subscriptions_scan", _AH + "subscriptions", "scan_tick", "subscriptions", daily_at="05:00"),  # S3
    # task 0127: no switch on purpose: it acts only while a Claude login outage is open
    Hook("login_probe", _AH + "login_outage", "probe_tick", None, every_s=300),
    # task 0133 (WP4): selfheal dir for the digest + mail watch 30 -> 10 min once per job
    Hook("quiet", _AH + "quiet", "tick", "quiet_system", every_s=300),
    # task 0141: Shelly tidies up herself (duplicates, past items, incidents)
    Hook("tidy", _AH + "tidy", "tick", "self_tidy", every_s=900),
)


def state_path(home: Path) -> Path:
    return Path(home) / "run" / STATE_FILE


def read_state(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, sort_keys=True)
    os.replace(tmp, path)


class HookRunner:
    def __init__(self, state_file: Path, tz: str = "", switches: SW.Switches | None = None, hooks=HOOKS):
        self.path = Path(state_file)
        self.tz = tz
        self.switches = switches
        self.hooks = hooks
        self._state: dict | None = None

    def _sw(self, key: str) -> bool:
        return (self.switches or SW.default()).enabled(key)

    def _due(self, h: Hook, now: datetime) -> bool:
        st = (self._state or {}).get(h.name) or {}
        if h.every_s is not None:
            last = st.get("at")
            if not last:
                return True
            try:
                return (
                    now - datetime.fromisoformat(last.replace("Z", "+00:00"))
                ).total_seconds() >= h.every_s
            except ValueError:
                return True
        if h.daily_at is not None:
            local = now.astimezone(ZoneInfo(self.tz)) if self.tz else now.astimezone()
            return local.strftime("%H:%M") >= h.daily_at and st.get("day") != local.date().isoformat()
        return False

    def run(self, co, now: datetime | None = None) -> list[str]:
        """Run every due hook once. Returns the names that ran (tests, logs). Never raises."""
        first = self._state is None  # the first pass after a (re)start: hooks seen for the first time
        if first:
            self._state = read_state(self.path)
        now = now or co.db.clock()
        ran: list[str] = []
        seeded = False
        for h in self.hooks:
            try:
                if first and h.daily_at is not None and h.name not in self._state and self._due(h, now):
                    # review round 1 (finding 13): a daily hook never seen before, at the start
                    # after a deploy past its time (10:00): today counts as done, it runs at its
                    # next slot instead of right after the deploy
                    local = now.astimezone(ZoneInfo(self.tz)) if self.tz else now.astimezone()
                    self._state[h.name] = {"day": local.date().isoformat(), "seeded": True, "ok": True}
                    seeded = True
                    continue
                if not self._due(h, now):
                    continue
                if h.switch is not None and not self._sw(h.switch):
                    continue
                fn = getattr(importlib.import_module(h.module), h.func)
                local = now.astimezone(ZoneInfo(self.tz)) if self.tz else now.astimezone()
                entry = {"at": now.isoformat(), "day": local.date().isoformat(), "ok": True}
                try:
                    fn(co, now)
                except Exception:  # noqa: BLE001 - a package bug must never break maintenance
                    log.exception("awareness hook %s failed", h.name)
                    entry["ok"] = False
                self._state[h.name] = entry
                ran.append(h.name)
            except Exception:  # noqa: BLE001
                log.exception("awareness hook %s could not run", h.name)
        if ran or seeded:
            try:
                _write_state(self.path, self._state)
            except OSError as e:
                log.warning("awareness hooks state not saved: %s", e)
        return ran
