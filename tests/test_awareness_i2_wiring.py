"""Task 0091 (I2, round 1): the cross points of the wave-2 packages that ship in round 1, one
focused test each.

- A5 x A9: triage's `tracker` field is checked against A9's real tracker rows (made by
  `tracker_create`, not a hand-written row); the signal carries the tracker title; a paused or
  unknown tracker is dropped.
- A5 x A6: a fact from triage (external, pending) is listed in A6's review and expires after 30
  days through A6's hourly hook.
- A2c: with harbor-mac < 1.4.0 the coordinator does not write `harbor-mac-targets.json` at all
  when it has no `extra` section (one write, a removal, only when one exists); with
  `list_routing: false` nothing routes.
- Round 1 deploy: migrations gapless 1-35; with the deploy's first `awareness.json` every table
  owned by a feature that is not on yet stays empty through migration and a week of maintenance
  ticks, and none of their hooks or ops runs.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import pytest
import test_awareness_list_routing as LRT
from phase1_helpers import AUTH, Harness
from test_awareness_list_routing import (
    LR,
    SCOPE,
    O,
    allow,
    ctx,
    helper_calls,
    install_helper,
    lines,
    routing_tasks,
    targets,
)
from test_email_path import _complete, _register
from test_email_path import _setup as _mail_setup
from test_triage_awareness import _triaged_report

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import learn as LT
from agent_harbor.awareness import switches as SW
from agent_harbor.db import repository as R
from agent_harbor.engine import act
from agent_harbor.engine import review as RV
from agent_harbor.engine import triage_brief as TB
from agent_harbor.worker import engine_email as W

P = "owner"
env = LRT.env  # noqa: F811  (fixture re-export)

# handoff 2026-10-28 section 14 step 0: the deploy's first awareness.json
DEPLOY_OFF = (
    "attention_delivery",
    "calendar_watch",
    "reminders_watch",
    "learn",
    "memory_backfill",
    "data_map",
    "list_routing",
    "trackers",
)


@pytest.fixture
def all_on(tmp_path):
    p = tmp_path / "aw-all-on.json"
    p.write_text("{}")
    SW.set_path(p)
    yield p
    SW.set_path(None)


def _seed_profile(h) -> None:
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1


def _words(h):
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"]
    return act.CallContext("shelly", SCOPE, P, P, "words", None, int(conv))


def _create_tracker(h, title: str) -> int:
    r = h.service.engine_desk.call(_words(h), "tracker_create", {"title": title, "brief": f"track {title}"})
    assert r.status == "ok", r.text
    return int(r.data["tracker_id"])


async def _one_triage(h, store, jid, eng, items):
    """Start, tick the mail watch, lease it, complete it with `items` as the triage answer."""
    await h.start()
    h.clock.advance(600)
    eng.tick()
    c = _register(h, {W.ENGINE_CAPABILITY: True})
    lease = c.post("/v1/lease/next").json()["task"]
    e = lease["engine"]
    _complete(c, lease, _triaged_report(e, items, sha=W.awareness_sha(e["awareness"])))
    return e


# ---- a. A5's tracker field against A9's tracker rows ----------------------------------------------------


async def test_triage_tracker_field_checks_a9_rows_and_the_signal_carries_the_title(tmp_path, all_on):
    h, store, jid, eng = _mail_setup(tmp_path)
    _seed_profile(h)
    trip = _create_tracker(h, "Vacations")
    paused = _create_tracker(h, "Remodel")
    r = h.service.engine_desk.call(_words(h), "tracker_pause", {"id": paused})
    assert r.status == "ok", r.text
    # A5 reads A9's rows: only the active tracker is offered (same person and scope)
    with h.db.tx() as c:
        assert TB.trackers(c, P, SCOPE) == [{"id": trip, "title": "Vacations"}]
        assert TB.tracker_title(c, P, SCOPE, trip) == "Vacations"
        assert TB.tracker_title(c, P, SCOPE, paused) is None
        assert TB.tracker_title(c, "andy", SCOPE, trip) is None  # another person: not his tracker
    items = [
        {"item": "m1", "relevance": "act", "summary": "Flight booked", "urgency": "now", "tracker": trip},
        {"item": "m2", "relevance": "act", "summary": "Tile quote", "urgency": "today", "tracker": paused},
    ]
    e = await _one_triage(h, store, jid, eng, items)
    assert e["trackers"] == [{"id": trip, "title": "Vacations"}]  # the lease the worker saw
    sigs = {r["title"]: r for r in h.db.query("SELECT * FROM signal WHERE source='mail'")}
    s1, s2 = sigs["Mail from Airline: Booking 1"], sigs["Mail from Airline: Booking 2"]
    assert "(tracker: Vacations)" in s1["why"] and s1["person"] == P and s1["scope"] == SCOPE
    assert "tracker" not in s2["why"]  # paused: dropped by the coordinator's re-check


# ---- b. A5's pending facts in A6's review, and their expiry -----------------------------------------------


async def test_triage_facts_are_listed_in_the_a6_review_and_expire_after_30_days(tmp_path, all_on):
    h, store, jid, eng = _mail_setup(tmp_path)
    _seed_profile(h)
    t0 = h.clock()
    items = [
        {
            "item": "m1",
            "relevance": "info",
            "summary": "School note",
            "facts": [{"kind": "fact", "subject": "School", "text": "School closes on Nov 20"}],
        }
    ]
    await _one_triage(h, store, jid, eng, items)
    fact = h.db.one("SELECT * FROM memory_item WHERE source_kind='triage'")
    assert (fact["trust"], fact["status"], fact["person"], fact["scope"]) == ("external", "pending", P, SCOPE)
    # A1's add on a connection stamps wall-clock time (as in production), not the test clock
    made = datetime.fromisoformat(fact["created_at"].replace("Z", "+00:00"))
    # A6 lists it in the weekly review (the "please confirm" part) ...
    ri = RV.review_items(h.db, SCOPE, made, since=min(t0, made) - timedelta(days=7))
    assert [d["memory_id"] for d in ri["pending"]] == [fact["memory_id"]]
    text, n = RV.build_review(h.db, SCOPE, made, "UTC", since=min(t0, made) - timedelta(days=7))
    assert n >= 1 and "School closes on Nov 20" in text
    # ... and A6's hourly hook expires it once it is 30 days old without an answer
    assert LT.expire_hourly(h.service, made + timedelta(days=29)) == 0
    assert LT.expire_hourly(h.service, made + timedelta(days=30, hours=1)) == 1
    row = h.db.one("SELECT status FROM memory_item WHERE memory_id=?", (fact["memory_id"],))
    assert row[0] == "expired"
    assert RV.review_items(h.db, SCOPE, made + timedelta(days=31))["pending"] == []


# ---- c. A2c: the targets file under an old helper, and the switch -----------------------------------------


def _file_state(path):
    st = os.stat(path)
    return (path.read_bytes(), st.st_mtime_ns, st.st_ino)


@pytest.mark.parametrize("version", ["1.3.1", "1.3.9"])
@pytest.mark.parametrize("switch_on", [True, False])
def test_old_helper_without_extra_means_no_targets_write_at_all(env, monkeypatch, version, switch_on):
    h = env.h
    tf = env.home / "config" / LR.TARGETS_FILE
    install_helper(env.home, version)
    allow(env, "Super")  # a list he allowed: under 1.4 this would add an `extra` section
    if not switch_on:
        env.sw.write_text('{"list_routing": false}')
    writes = []
    real = LR._write_atomic
    monkeypatch.setattr(LR, "_write_atomic", lambda p, o: (writes.append(p), real(p, o)))
    before = _file_state(tf)
    for _ in range(3):
        LR.tick(h.service)
    assert LR.sync_targets(h.service, P, SCOPE, routing_on=switch_on) == "helper_old"
    assert writes == [] and _file_state(tf) == before  # no write, not even the same bytes again


def test_old_helper_with_a_stale_extra_writes_once_to_remove_it(env, monkeypatch):
    h = env.h
    tf = env.home / "config" / LR.TARGETS_FILE
    allow(env, "Super")
    LR.tick(h.service)  # helper 1.4.0: extra written
    assert "extra" in targets(env.home)["reminders"]
    install_helper(env.home, "1.3.1")  # rollback
    writes = []
    real = LR._write_atomic
    monkeypatch.setattr(LR, "_write_atomic", lambda p, o: (writes.append(p), real(p, o)))
    for _ in range(3):
        LR.tick(h.service)
    assert writes == [tf]  # one removal, then in line: no more writes
    assert "extra" not in targets(env.home)["reminders"]


def test_switch_off_nothing_routes(env, monkeypatch):
    h = env.h
    allow(env, "Super")
    env.sw.write_text('{"list_routing": false}')  # the deploy's first awareness.json
    writes = []
    monkeypatch.setattr(LR, "_write_atomic", lambda p, o: writes.append(p))
    before = targets(env.home)
    assert O.available("reminder_add") is False
    for text in ("milk", "paracetamol", "pagar luz"):
        r = h.service.engine_desk.call(ctx(env), "reminder_add", {"text": text, "list_hint": "Super"})
        assert r.status == "refused" and "not available yet" in r.text
    LR.tick(h.service)
    assert writes == [] and targets(env.home) == before
    assert routing_tasks(env) == [] and lines(env) == [] and helper_calls(env.home) == []
    n = h.db.one("SELECT COUNT(*) FROM engine_action WHERE type=?", (LR.OP,))[0]
    assert n == 0


# ---- d. round 1 deploy: migrations, and the dark tables stay empty ----------------------------------------


# tables owned by the features the deploy keeps off (their only writers are behind those switches)
DARK_TABLES = (
    "data_map",  # data_map (A2b); list_routing (A2c) only edits rows that exist
    "calendar_class",  # calendar_watch (A8)
    "calendar_period",  # calendar_watch / reminders_watch (A8)
    "tracker",  # trackers (A9)
    "tracker_entry",
    "tracker_event",
    "attention_weight",  # attention_delivery (A7: feedback on pushed signals)
    "memory_item",  # learn (A6), memory_backfill (A1); chat "remember" needs a message
    "memory_event",
)


def test_round1_migrations_gapless_and_schema_matches():
    every = R.migration_files()
    assert [v for v, _, _ in every] == list(range(1, len(every) + 1)) and len(every) >= 35


def test_round1_dark_tables_stay_empty_through_maintenance_with_the_deploy_switches(tmp_path):
    sw = tmp_path / "awareness.json"
    sw.write_text(json.dumps(dict.fromkeys(DEPLOY_OFF, False)))
    sw.chmod(0o600)
    SW.set_path(sw)
    try:
        h = Harness(tmp_path)
        assert h.db.schema_version() == len(R.migration_files())
        _seed_profile(h)
        assert all(not SW.enabled(k) for k in DEPLOY_OFF)
        assert all(SW.enabled(k) for k in ("brief", "summaries", "consolidate"))
        ran: set[str] = set()
        runner = HK.HookRunner(tmp_path / "hooks.json", "UTC")
        real_run = runner.run
        runner.run = lambda co, now=None: ran.update(real_run(co, now)) or []
        h.service._aw_hooks = runner
        start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)  # a Sunday: the weekly review day included
        for k in range(8 * 24):  # a week and a day of hourly maintenance (03:30, 06:00, mornings)
            h.clock.t = start + timedelta(hours=k)
            h.service.maintenance()
        gated_off = {x.name for x in HK.HOOKS if x.switch in DEPLOY_OFF}
        assert gated_off and not (ran & gated_off), ran & gated_off
        assert "consolidate" in ran  # a hook that is on did run: the runner was live
        for t in DARK_TABLES:
            assert h.db.one(f"SELECT COUNT(*) FROM {t}")[0] == 0, t
        # and no writer is reachable through an op either
        for op in ("reminder_add",):
            assert O.available(op) is False
        r = h.service.engine_desk.call(_words(h), "tracker_create", {"title": "Vacations", "brief": "b"})
        assert r.status == "refused"
        assert h.db.one("SELECT COUNT(*) FROM tracker")[0] == 0
    finally:
        SW.set_path(None)
