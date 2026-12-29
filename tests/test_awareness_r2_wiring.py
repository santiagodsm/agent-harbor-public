"""Task 0094 (round-2 integration): A4b access enforcement x round 1 (A2, A2c) and A10.

a. A2c `reminder_add` checks `access.reminders.write` (A4b) before any write: false -> refused
   with a clear line (also its [Undo], an item waiting for a list card, and the worker step).
b. A10's mail/Drive sources honour A4b: `access.drive.<account>` off (or `tools.drive.enabled`
   false) and `tools.mail.enabled` false -> the source is skipped with a note. A4b has no mail
   read level (`access.mail.accounts` is not writable) and no web key.
c. The lease carries A4b's snapshot next to A2's brief and A2c's routing step; the worker checks
   the hash for every engine step added in round 1 (they all run under `access.use`).
d. No setting rows = round-1 behaviour exactly (chat, act, run, engine steps).
e. A10 adds no switch: it sits under `trackers`.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
import test_awareness_list_routing as LRT
from phase1_helpers import AUTH
from test_access_a4b import EVENT, REMINDER, SEND, chat_lease, prepare, snap
from test_awareness_list_routing import LR, ST, allow, ctx, helper_calls, lines, routing_tasks, step, targets
from test_awareness_tracker_sources import OWN, by_source, cloud, create, mail, rig_with  # noqa: F401
from test_awareness_trackers import NOW, switches_file  # noqa: F401
from test_email_path import items2, pol
from test_mail_store import ACC
from test_settings_a4a import seeded

from agent_harbor.awareness import access as A
from agent_harbor.awareness import settings as S
from agent_harbor.awareness import settings_registry as REG
from agent_harbor.awareness import switches as SW
from agent_harbor.awareness import trackers as TR
from agent_harbor.engine import executor as X
from agent_harbor.worker import daemon as DMN
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import engine_list_routing as WL
from agent_harbor.worker import engine_tracker as ET
from agent_harbor.worker import engine_web as WEB
from agent_harbor.worker import tracker_sources as WS

env = LRT.env  # noqa: F811  (fixture re-export)
SCOPE = "personal:owner"


@pytest.fixture(autouse=True)
def _unbind():
    yield
    S.unbind()


def set_setting(db, key, value) -> None:
    """His tap (A4a propose + decide), the path /settings set and the chat card use."""
    row = ST.propose(db, "owner", SCOPE, key, value, requested_by=f"telegram:{AUTH}", origin="command")
    d = ST.decide(db, row["change_id"], True, AUTH, AUTH, "private", row["payload_sha256"][:12])
    assert d.ok, d


# ---- a. reminder_add x access.reminders.write ----------------------------------------------------------


def test_reminder_add_refused_when_reminder_writes_are_off(env, monkeypatch):
    h = env.h
    allow(env, "Super")
    set_setting(h.db, "access.reminders.write", False)
    writes = []
    monkeypatch.setattr(LR, "_write_atomic", lambda p, o: writes.append(p))
    before_tg = targets(env.home)
    before_kw = h.db.one("SELECT keywords FROM data_map WHERE name='Super'")[0]
    for args in ({"text": "milk"}, {"text": "huevos", "list_hint": "Super"}, {"text": "pagar luz"}):
        r = h.service.engine_desk.call(ctx(env), "reminder_add", args)
        assert r.status == "refused", r.text
        assert "reminder writes are off (setting access.reminders.write)" in r.text
    # nothing written anywhere: no action row, no routing step, no helper call, no targets write
    assert h.db.one("SELECT COUNT(*) FROM engine_action WHERE type=?", (LR.OP,))[0] == 0
    assert routing_tasks(env) == [] and helper_calls(env.home) == []
    assert writes == [] and targets(env.home) == before_tg
    assert h.db.one("SELECT keywords FROM data_map WHERE name='Super'")[0] == before_kw
    # back on (his tap): it works again, as in round 1
    set_setting(h.db, "access.reminders.write", True)
    r = h.service.engine_desk.call(ctx(env), "reminder_add", {"text": "milk"})
    assert r.status == "ok" and "Super" in r.text, r.text


def test_undo_refused_when_reminder_writes_are_off(env):
    h = env.h
    d = h.service.engine_desk
    allow(env, "Super")
    assert d.call(ctx(env), "reminder_add", {"text": "milk"}).status == "ok"
    step(env)
    cb = json.loads(lines(env)[-1]["reply_markup"])["inline_keyboard"][0][0]["callback_data"]
    set_setting(h.db, "access.reminders.write", False)
    text, ok = d.undo(AUTH, AUTH, "private", cb)
    assert not ok and "reminder writes are off" in text
    assert len(routing_tasks(env)) == 1  # no undo step queued
    assert [x["argv"] for x in helper_calls(env.home)] == [["rem", "create"]]


def test_waiting_item_dropped_when_writes_turned_off_before_his_yes(env):
    h = env.h
    d = h.service.engine_desk
    r = d.call(ctx(env), "reminder_add", {"text": "huevos"})  # Super not allowed yet: the card
    assert "Should I add things to Super from now on?" in r.text, r.text
    card = lines(env, "settings:card")[-1]
    set_setting(h.db, "access.reminders.write", False)
    yes = json.loads(card["reply_markup"])["inline_keyboard"][0][0]["callback_data"]
    _, cid, hp = ST.parse_callback(yes)
    assert ST.decide(h.db, cid, True, AUTH, AUTH, "private", hp).ok
    LR.tick(h.service)
    assert routing_tasks(env) == [] and helper_calls(env.home) == []
    a = h.db.one("SELECT result FROM engine_action WHERE type=?", (LR.OP,))
    assert json.loads(a[0])["data"]["write"] == "dropped"
    assert "Not added: huevos (reminder writes are off" in lines(env)[-1]["text"]


def test_worker_routing_step_checks_the_verified_snapshot(env):
    h = env.h
    allow(env, "Super")
    assert h.service.engine_desk.call(ctx(env), "reminder_add", {"text": "milk"}).status == "ok"
    c = LRT.worker(h)
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["engine"]["mode"] == "list_routing" and A.LEASE_KEY in lease  # c: both in one lease
    assert lease[A.LEASE_KEY]["person"] == "owner" and lease[A.LEASE_KEY]["scope"] == SCOPE
    cfg = SimpleNamespace()
    off = {**lease, A.LEASE_KEY: snap({"access.reminders.write": False})}
    tampered = {**lease, A.LEASE_KEY: {**lease[A.LEASE_KEY], "values": {}}}
    for task in (off, tampered):  # his setting off, or a hash that does not match: fail closed
        with A.use(task):
            res = WL.run_list_routing(cfg, task, "mini agent", settings=env.settings)
        assert not res.ok and "reminder writes are off" in res.error
    assert helper_calls(env.home) == []
    with A.use(lease):  # the real snapshot (no rows: defaults) -> written, as in round 1
        res = WL.run_list_routing(cfg, lease, "mini agent", settings=env.settings)
    assert res.ok, res.error
    assert [x["argv"] for x in helper_calls(env.home)] == [["rem", "create"]]


# ---- b. A10 sources x access.drive / tools ---------------------------------------------------------------


def run_with_view(rig) -> list:
    """Rig.run, but each step under the lease's verified settings (what worker/daemon.py does)."""
    tids = TR.trackers_tick(rig.h.service, rig.h.clock.t)
    out = []
    for _ in tids:
        lease = rig.c.post("/v1/lease/next").json()["task"]
        assert A.LEASE_KEY in lease
        with A.use(lease):
            res = ET.run_tracker(None, lease["engine"], rig.s, runner=rig.model)
        eid, fence = lease["execution_id"], lease["fencing_token"]
        rig.c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
        body = {"fencing_token": fence, "status": "completed" if res.ok else "failed", "result": res.result}
        assert (
            rig.c.post(f"/v1/executions/{eid}/complete", json={**body, "error": res.error}).status_code == 200
        )
        out.append((lease, res))
    return out


def test_drive_source_skipped_when_his_drive_access_is_off(tmp_path, monkeypatch, cloud):  # noqa: F811
    from agent_harbor.connectors import drive_folder as D

    seen = []
    real = D.run_child
    monkeypatch.setattr(D, "run_child", lambda m, r, t: seen.append(r["op"]) or real(m, r, t))
    rig = rig_with(tmp_path, monkeypatch, cloud=cloud)
    set_setting(rig.h.db, "access.drive.personal", "off")
    create(rig, {"drive": {"paths": ["My Drive/Casa/Remodel"]}})
    [(lease, res)] = run_with_view(rig)
    rep = json.loads(res.result)["engine"]
    assert res.ok and rep["skipped_sources"] == [
        "drive: Drive personal access is off (setting access.drive.personal)"
    ]
    assert seen == [] and by_source(rig) == {}  # the folder is never touched
    # read is enough for a listing (also the restricted view of a tampered snapshot)
    for task in ({A.LEASE_KEY: snap({"access.drive.personal": "read"})}, {A.LEASE_KEY: {"values": {}}}):
        with A.use(task):
            assert WS.read_drive(OWN, {"paths": ["My Drive/Casa/Remodel"]}, rig.s, lambda: True).candidates
    with A.use({A.LEASE_KEY: snap({"tools.drive.enabled": False})}):
        with pytest.raises(ET.SourceSkipped, match="tools.drive.enabled"):
            WS.read_drive(OWN, {"paths": ["My Drive/Casa/Remodel"]}, rig.s, lambda: True)


def test_mail_source_skipped_when_the_mail_tool_is_off_and_unchanged_otherwise(
    tmp_path,
    monkeypatch,
    mail,  # noqa: F811
):
    from agent_harbor.connectors import mail_store as MS

    store, _ = mail
    store.add(
        ACC, "INBOX", "<q1@b>", subject="Quote", received=NOW.timestamp() - 3600, sender="ana@b.example"
    )
    seen = []
    real = MS.run_child
    monkeypatch.setattr(MS, "run_child", lambda m, r, t: seen.append(r["op"]) or real(m, r, t))
    rig = rig_with(tmp_path, monkeypatch, mail=mail)
    cfg = {"senders": ["@b.example"]}
    with A.use({A.LEASE_KEY: snap({"tools.mail.enabled": False})}):
        with pytest.raises(ET.SourceSkipped, match="tools.mail.enabled"):
            WS.read_mail(OWN, cfg, rig.s, lambda: True)
    assert seen == []
    # Drive read only / every write off / a tampered snapshot: mail is still read (no mail key)
    for task in ({A.LEASE_KEY: snap(dict(A.RESTRICTED))}, {A.LEASE_KEY: {"values": {}}}, {}):
        with A.use(task):
            assert [c["external_id"] for c in WS.read_mail(OWN, cfg, rig.s, lambda: True).candidates] == [
                "<q1@b>"
            ]
    # A4b's mail key is not in the snapshot (it cannot be set yet), so there is nothing else to honour
    assert not any(k.startswith("access.mail.") for k in A.FIXED_KEYS)
    assert any(k.startswith("access.mail.") for k in REG.NOT_YET)


# ---- c. lease: snapshot + A2 brief + A2c step; daemon wraps every round-1 engine step ------------


def test_chat_lease_carries_the_brief_and_the_snapshot(tmp_path):
    from phase1_helpers import Clock
    from test_awareness_brief import MINI, seed_all
    from test_awareness_brief import chat_lease as brief_lease

    from agent_harbor.db.repository import Database

    SW.set_path(tmp_path / "missing.json")  # brief stays on with no file
    db = Database(tmp_path / "a.sqlite", Clock())
    db.migrate()
    db.register_agent(MINI, MINI, "h", "darwin", 1, "2.1.311", {})
    with db.tx() as c:
        c.execute(
            "INSERT INTO profile_person (person, telegram_user_id, created_at) VALUES ('owner', ?, ?)",
            (AUTH, db.now()),
        )
    seed_all(db)
    lease = brief_lease(db, "book the dentist")
    assert "dentist" in lease["awareness"].lower()
    s = lease[A.LEASE_KEY]
    assert s["person"] == "owner" and s["scope"] == SCOPE and A.verify(lease).ok
    SW.set_path(None)


class _Res:
    ok, result, error, session_id, cost_usd, num_turns, duration_ms = True, "{}", None, None, None, None, None
    claude_version = model = branch = base_sha = commit_sha = review = context = summary = None
    context_tokens = local = None
    children: list = []
    lease_lost = False


# every engine mode a round-1 package added, and the A2c routing step
ROUND1_STEPS = [
    {"mode": "calendar"},  # A8 calendar watch, reminders observer, classification
    {"mode": "data_map"},  # A2b
    {"mode": "tracker"},  # A9 + A10
    {"mode": "preview", "kind": "learn"},  # A6 learn / consolidate run as owner preview steps
    {"mode": "preview", "kind": "consolidate"},
    {"mode": "preview", "kind": "backfill"},  # A1 memory backfill
    {"mode": "preview", "kind": "brief"},  # P1 preview
    {"mode": "list_routing", "op": "write"},  # A2c
]


@pytest.mark.parametrize("eng", ROUND1_STEPS, ids=lambda e: f"{e['mode']}-{e.get('kind', e.get('op'))}")
def test_daemon_checks_the_snapshot_for_every_round1_engine_step(tmp_path, monkeypatch, eng):
    from phase1_helpers import Harness

    h = Harness(tmp_path)
    seen = []

    def spy(*a, **k):
        seen.append(A.current())
        return _Res()

    monkeypatch.setattr(W, "run_engine_task", spy)
    monkeypatch.setattr(WEB, "run_web_task", spy)
    monkeypatch.setattr(WL, "run_list_routing", spy)
    good = snap({"access.calendar.write": False})
    bad = {**good, "values": {}}
    for s, want_ok in ((good, True), (bad, False), (None, True)):
        task = {
            "task_id": 7,
            "execution_id": 9,
            "fencing_token": 1,
            "kind": "chat",
            "required_capability": W.ENGINE_CAPABILITY,
            "engine": dict(eng),
        }
        if s is not None:
            task[A.LEASE_KEY] = s

        def handler(req, task=task):
            if req.url.path.endswith("/lease/next"):
                return httpx.Response(200, json={"task": task})
            return httpx.Response(200, json={})

        d = DMN.WorkerDaemon(
            h.worker_cfg(), httpx.Client(transport=httpx.MockTransport(handler), base_url="http://c")
        )
        d.run_once()
        v = seen[-1]
        assert v.ok is want_ok and v.present is (s is not None)
        if s is good:
            assert v.write("calendar") is False
        if s is bad:
            assert v.values == A.RESTRICTED
    assert len(seen) == 3


# ---- d. defaults: round-1 behaviour exactly ---------------------------------------------------------------


async def test_no_rows_is_round1_behaviour_for_chat_act_run_and_engine_steps(tmp_path, monkeypatch):
    # task 0107: the mini-only browser tool loads only with a verified person (the snapshot), so
    # it is kept out of this with/without-snapshot comparison (not on a browser machine)
    monkeypatch.setenv("HARBOR_MACHINE", "no-browser")
    h = seeded(tmp_path)
    await h.start()
    lease = chat_lease(h)
    act = {**lease, "engine": {"ticket": "t", "act": True}}
    for task in (lease, act):  # chat and act sessions: argv, env, tools, warnings identical
        without = {k: v for k, v in task.items() if k != A.LEASE_KEY}
        a, b = prepare(h, task), prepare(h, without)
        assert (a.argv, a.env, a.cli_tools, a.warnings) == (b.argv, b.env, b.cli_tools, b.warnings)
    props = [REMINDER, EVENT, SEND, {"type": "draft_reply", "item": "m1", "body": "Thanks"}]
    for p in (pol(), pol(calendar_writes=True), pol(reminder_writes=True, calendar_writes=True)):
        base = X.decide(props, items2(), p)  # a run (web) or mail engine step: same decisions
        with A.use(lease):
            assert X.decide(props, items2(), p) == base
    # every engine step: the default view changes nothing it reads
    v = A.verify(lease)
    assert v.ok and all(v.write(w) for w in ("calendar", "reminders", "contacts"))
    assert (
        v.drive("personal") == v.drive("work") == "full" and v.tool_enabled("mail") and A.session_env(v) == {}
    )


# ---- e. A10 sits under `trackers` ----------------------------------------------------------------


def test_a10_adds_no_switch_and_trackers_off_reads_nothing(tmp_path, monkeypatch, mail):  # noqa: F811
    assert not any(k in SW.KEYS for k in ("tracker_sources", "mail_source", "drive_source", "web_source"))
    assert "trackers" in SW.FAIL_CLOSED
    rig = rig_with(tmp_path, monkeypatch, mail=mail)
    create(rig, {"mail": {"senders": ["@b.example"]}})
    (tmp_path / "awareness.json").write_text(json.dumps({"trackers": False}))
    from agent_harbor.awareness import hooks as HK

    hook = next(x for x in HK.HOOKS if x.name == "trackers")
    assert hook.switch == "trackers"  # the runner never calls trackers_tick with it off
    # a step queued before the switch went off: the lease closes it, no source is read
    TR.trackers_tick(rig.h.service, rig.h.clock.t)
    eng = rig.c.post("/v1/lease/next").json()["task"]["engine"]
    assert eng["mode"] == "closed" and eng["decision"] == "switch trackers off"
    args = {"title": "X", "kind": "project", "brief": "b", "sources": {"drive": {"paths": ["A"]}}}
    res = rig.desk.call(rig.words, "tracker_create", args)
    assert res.status == "refused" and "switched off" in res.text
