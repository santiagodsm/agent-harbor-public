"""Task 0087 (A6): learning after conversations, nightly consolidation, the weekly "what I learned".

the design notes b-c, 2.5 part 2, 2.6, 6.6, section 10 A6 acceptance tests; decisions
1 and 2 (learned notes active at once, at most 6 learn runs a day after 30 idle minutes).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, STRANGER, Harness
from test_ask_tool import btn, callback

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import consolidate as CO
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import learn as LT
from agent_harbor.awareness import memory as MEM
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import switches as SW
from agent_harbor.engine import review as RV
from agent_harbor.gateway import rules_command as RC
from agent_harbor.worker import engine_learn as EL

P, SC = "owner", "personal:owner"
T0 = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)  # a Sunday


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")


@pytest.fixture
def sw(tmp_path):
    """learn and consolidate ON (conftest turns them off for the older suites)."""
    p = tmp_path / "aw-on.json"
    p.write_text(json.dumps({"attention_delivery": False, "summaries": False}))
    SW.set_path(p)
    yield p
    SW.set_path(None)


@pytest.fixture
def h(tmp_path, sw) -> Harness:
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    return h


def conv(h, thread=None) -> int:
    return int(
        h.db.conversation_for(AUTH, thread, f"t{thread}", f"T{thread}", "mini-worker")["conversation_id"]
    )


def talk(h, cid, his: list[str], replies: bool = True) -> list[int]:
    """His messages (with an agent reply after each). Returns his message ids."""
    ids = []
    for t in his:
        ids.append(h.db.add_message(cid, "in", "user", t))
        if replies:
            h.db.add_message(cid, "out", "mini-worker", f"Noted: {t}")
    return ids


def item(h, mid):
    return h.db.one("SELECT * FROM memory_item WHERE memory_id=?", (mid,))


def stated(h, subject, text, kind="fact"):
    return MEM.add(
        h.db,
        P,
        SC,
        kind=kind,
        subject=subject,
        text=text,
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="telegram:1",
    )


def learned(h, subject, text, kind="fact", trust="inferred"):
    return MEM.add(
        h.db,
        P,
        SC,
        kind=kind,
        subject=subject,
        text=text,
        trust=trust,
        source_kind="extraction",
        source_ref="",
        created_by="learn:test",
    )


def learn_tasks(h):
    return LT.steps(h.db, "learn", P, SC)


def register(h):
    from agent_harbor.worker import engine_email as W

    c = h.client(MINI_TOKEN)
    reg = {
        "protocol_version": 1,
        "hostname": "h",
        "claude_version": "2.1.311",
        "capabilities": {W.ENGINE_CAPABILITY: True},
    }
    assert c.post("/v1/register", json=reg).status_code == 200
    return c


def run_one(h, c, monkeypatch, answer: dict, seen: dict | None = None):
    """Lease the next step, run the REAL worker step with a fake Claude process, complete it."""
    from agent_harbor.worker import engine_email as W

    lease = c.post("/v1/lease/next").json()["task"]
    calls = seen if seen is not None else {}

    def fake_invoke(cmd, prompt, cwd, timeout_s, tick, poll_s):
        calls.update(cmd=cmd, prompt=prompt, timeout=timeout_s)
        out = {"type": "result", "is_error": False, "structured_output": answer, "total_cost_usd": 0.09}
        return 0, json.dumps(out), ""

    monkeypatch.setattr(W, "_invoke_triage", fake_invoke)
    monkeypatch.setattr(EL, "MEMORY_GATE", lambda: (True, ""))
    res = W.run_engine_task(None, lease, "mini")
    assert res.ok, res
    r = c.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={
            "fencing_token": lease["fencing_token"],
            "status": "completed",
            "result": res.result,
            "cost_usd": 0.09,
        },
    )
    assert r.status_code == 200, r.text
    return lease, calls


# ---- the trigger -------------------------------------------------------------------------------------


def test_learn_waits_30_idle_minutes_skips_small_conversations_and_runs_once_per_window(h):
    h.clock.t = T0
    big, small = conv(h, 11), conv(h, 12)
    talk(h, big, ["Maya starts piano on Thursdays", "Andy prefers the window seat", "We moved to Springfield"])
    talk(h, small, ["hi", "thanks"])
    h.clock.advance(10 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 0  # still within 30 minutes
    h.clock.advance(21 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 1
    [(t, spec)] = learn_tasks(h)
    a = spec["args"]
    assert a["conversation"] == str(big) and a["after"] == "0" and spec["deliver"] == PV.DELIVER_OWNER
    assert (
        int(a["upto"]) == h.db.one("SELECT MAX(message_id) FROM message WHERE conversation_id=?", (big,))[0]
    )
    # the same window is never learned twice; the small one stays skipped
    h.clock.advance(60)
    assert LT.learn_tick(h.service, h.clock()) == 0
    # the small one grows to 3 of his messages: due after its own 30 quiet minutes
    talk(h, small, ["I am allergic to cats"])
    h.clock.advance(5 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 0
    h.clock.advance(30 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 1
    # commands and agent replies do not count as his messages
    c3 = conv(h, 13)
    talk(h, c3, ["/memory", "/rules review", "one real line"], replies=True)
    h.clock.advance(31 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 0


def test_no_daily_learn_cap_and_no_double_queue(h):
    """Task 0143b: every due conversation is queued (the old cap was 6 a day); a queued window is
    never queued twice."""
    h.clock.t = T0
    for i in range(8):
        talk(h, conv(h, 100 + i), [f"line one {i}", f"line two {i}", f"line three {i}"])
    h.clock.advance(31 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 8
    h.clock.advance(3600)
    assert LT.learn_tick(h.service, h.clock()) == 0
    assert len(learn_tasks(h)) == 8


# ---- extraction: evidence must be his -----------------------------------------------------------------


def test_extraction_drops_a_candidate_whose_evidence_is_an_agent_message_end_to_end(h, monkeypatch, tmp_path):
    monkeypatch.setenv("HARBOR_ENGINE_STATE_DIR", str(tmp_path / "eng"))
    h.clock.t = T0
    other = conv(h, 20)
    [foreign] = talk(h, other, ["unrelated"], replies=False)
    cid = conv(h, 21)
    his = talk(h, cid, ["Maya starts piano on Thursdays", "Andy prefers the window seat", "ok thanks"])
    agent = h.db.one(
        "SELECT message_id FROM message WHERE conversation_id=? AND direction='out' ORDER BY message_id",
        (cid,),
    )[0]
    known = learned(h, "Maya", "Maya is in grade 1", kind="person")
    h.clock.advance(31 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 1
    c = register(h)
    answer = {
        "candidates": [
            {
                "op": "add",
                "kind": "routine",
                "subject": "Maya",
                "text": "Maya has piano on Thursdays",
                "evidence_message_id": his[0],
            },
            {
                "op": "add",
                "kind": "preference",
                "subject": "Andy",
                "text": "Andy likes the window seat",
                "evidence_message_id": agent,
            },  # Shelly's reply: dropped
            {
                "op": "add",
                "kind": "fact",
                "subject": "x",
                "text": "Something from elsewhere",
                "evidence_message_id": foreign,
            },  # another conversation: dropped
            {
                "op": "add",
                "kind": "fact",
                "subject": "y",
                "text": "Made up evidence",
                "evidence_message_id": 99999,
            },
            {
                "op": "update",
                "kind": "person",
                "subject": "Maya",
                "text": "Maya is in grade 2",
                "memory_id": known,
                "evidence_message_id": his[2],
            },  # a learned item: superseded
        ]
    }
    seen = {}
    lease, _ = run_one(h, c, monkeypatch, answer, seen)
    eng = lease["engine"]
    assert eng["kind"] == "learn" and eng["model"] == "opus"
    # restricted: no tools, empty MCP, JSON schema, Opus; his lines outside the fence, replies inside
    cmd = seen["cmd"]
    assert (
        cmd[cmd.index("--tools") + 1] == ""
        and "--json-schema" in cmd
        and cmd[cmd.index("--model") + 1] == "opus"
    )
    prompt = seen["prompt"]
    assert f"[m{his[0]}] Owner: Maya starts piano" in prompt
    head, _, fenced = prompt.partition(EL.FENCE_BEGIN)
    assert "Noted: Maya starts piano" in fenced and "Noted:" not in head
    assert f"[m{agent}]" not in prompt  # agent replies carry no id
    rows = h.db.query("SELECT * FROM memory_item WHERE created_by LIKE 'learn:task:%' ORDER BY memory_id")
    assert [(r["text"], r["trust"], r["status"]) for r in rows] == [
        ("Maya has piano on Thursdays", "inferred", "active"),
        ("Maya is in grade 2", "inferred", "active"),
    ]
    assert rows[0]["confidence"] <= 0.7 and rows[0]["source_ref"] == f"message:{his[0]}"
    assert item(h, known)["status"] == "superseded"
    assert "(learned)" in MEM.line(MEM.as_dict(rows[0]))
    audit = h.db.one("SELECT metadata FROM audit_event WHERE operation='awareness.learn' AND result='ok'")
    meta = json.loads(audit[0])
    assert meta["dropped"] == 3 and meta["added"] == 1 and meta["updated"] == 1
    u = h.db.one("SELECT kind, model FROM engine_usage")
    assert (u["kind"], u["model"]) == ("learn", "opus")
    assert not h.db.query("SELECT 1 FROM outbound_message WHERE kind LIKE '%learn%'")


def test_learning_never_changes_a_stated_item_it_only_proposes(h):
    h.clock.t = T0
    cid = conv(h, 30)
    his = talk(h, cid, ["Actually Maya is in grade 2 now", "and", "ok"])
    sid = stated(h, "Maya", "Maya is in grade 1", kind="person")
    spec = {
        "awareness_preview": "learn",
        "person": P,
        "scope": SC,
        "caller": "shelly",
        "deliver": "telegram",
        "args": {"conversation": str(cid), "after": "0", "upto": str(his[-1] + 1)},
    }
    body = {
        "seen": {str(sid): LT.sha12("Maya is in grade 1")},
        "candidates": [
            {
                "op": "update",
                "kind": "person",
                "subject": "Maya",
                "text": "Maya is in grade 2",
                "memory_id": sid,
                "evidence_message_id": his[0],
            },
        ],
    }
    counts = LT.intake(h.db, spec, 1, body)
    assert counts["proposed"] == 1 and counts["updated"] == 0
    r = item(h, sid)
    assert (r["status"], r["text"], r["trust"]) == ("active", "Maya is in grade 1", "stated")
    [p] = CO.open_proposals(h.db, P, SC)
    assert p["item"]["memory_id"] == sid and "A newer note says: Maya is in grade 2" in p["question"]


# ---- consolidation ------------------------------------------------------------------------------------


def test_consolidation_is_skipped_under_ten_changes_and_queued_at_ten(h):
    h.clock.t = datetime(2026, 10, 26, 3, 30, tzinfo=UTC)
    for i in range(9):
        learned(h, f"s{i}", f"Learned line number {i}")
    assert CO.nightly(h.service, h.clock()) is None
    learned(h, "s9", "Learned line number nine")
    tid = CO.nightly(h.service, h.clock())
    assert tid is not None and len(LT.steps(h.db, "consolidate", P, SC)) == 1
    # the next night: nothing changed since -> skipped (its own changes never count)
    h.clock.t += timedelta(days=1)
    assert CO.nightly(h.service, h.clock()) is None


def test_consolidation_never_changes_a_stated_item_directly(h, monkeypatch, tmp_path):
    monkeypatch.setenv("HARBOR_ENGINE_STATE_DIR", str(tmp_path / "eng"))
    h.clock.t = datetime(2026, 10, 26, 3, 30, tzinfo=UTC)
    car = stated(h, "car", "Looking for a new car", kind="topic")
    home = stated(h, "home", "Home city is Lisbon")
    home_l = learned(h, "home", "Lives in Mexico City")
    d1 = learned(h, "gym", "Goes to the gym on Fridays", kind="routine")
    d2 = learned(h, "gym", "Gym every Friday", kind="routine")
    dup = learned(h, "car", "Is looking for a new car", kind="topic")
    for i in range(6):
        learned(h, f"f{i}", f"Filler line {i}")
    tid = CO.nightly(h.service, h.clock())
    assert tid
    c = register(h)
    answer = {
        "ops": [
            {"op": "stale", "id": car, "reason": "old"},  # stated: only proposed
            {
                "op": "supersede",
                "old_id": home,
                "new_id": home_l,
                "reason": "contradiction",
            },  # against the rule
            {"op": "supersede", "old_id": home_l, "new_id": home, "reason": "stated wins"},  # applied
            {"op": "merge", "ids": [d1, d2], "text": "Goes to the gym every Friday", "reason": "dup"},
            {"op": "merge", "ids": [car, dup], "text": "Wants a new car", "reason": "dup"},
            {"op": "stale", "id": 424242, "reason": "unknown id"},
        ]
    }
    lease, _ = run_one(h, c, monkeypatch, answer)
    assert lease["engine"]["kind"] == "consolidate" and lease["engine"]["model"] == "opus"
    for sid, text in ((car, "Looking for a new car"), (home, "Home city is Lisbon")):
        r = item(h, sid)
        assert (r["status"], r["text"], r["trust"]) == ("active", text, "stated")
        assert {e["op"] for e in h.db.query("SELECT op FROM memory_event WHERE memory_id=?", (sid,))} == {
            "create"
        }
    assert item(h, home_l)["status"] == "superseded"
    assert item(h, dup)["status"] == "superseded"
    assert {item(h, d1)["status"], item(h, d2)["status"]} == {"superseded"}
    assert (
        h.db.one(
            "SELECT COUNT(*) FROM memory_item WHERE text='Goes to the gym every Friday' AND status='active'"
        )[0]
        == 1
    )
    qs = CO.open_proposals(h.db, P, SC)
    assert [p["item"]["memory_id"] for p in qs] == [car] and qs[0][
        "question"
    ] == "Still true: Looking for a new car?"
    meta = json.loads(
        h.db.one("SELECT metadata FROM audit_event WHERE operation='awareness.consolidate' AND result='ok'")[
            0
        ]
    )
    assert meta["dropped"] == 2 and meta["proposed"] == 1
    assert h.db.one("SELECT kind, model FROM engine_usage")[:] == ("consolidate", "opus")


# ---- the Sunday review --------------------------------------------------------------------------------


async def test_review_shows_pending_facts_learned_notes_and_proposals_with_working_buttons(h, monkeypatch):
    monkeypatch.setattr(RC.RulesDesk, "tz", property(lambda self: "UTC"))
    await h.start()
    h.clock.t = T0
    f1 = MEM.add_fact(
        h.db, P, SC, "place", "dentist", "Dentist is Dr Ruiz at Clinica Norte", "external", "triage", "mail:1"
    )
    f2 = MEM.add_fact(
        h.db, P, SC, "fact", "school", "School closes on Nov 20", "external", "triage", "mail:2"
    )
    note = learned(h, "Maya", "Maya has piano on Thursdays", kind="routine")
    car = stated(h, "car", "Looking for a new car", kind="topic")
    CO.propose(h.db, P, SC, item(h, car), op="stale", origin="consolidate", caller="consolidate:task:1")
    h.clock.t = datetime(2026, 10, 25, 18, 5, tzinfo=UTC)
    assert await h.gw.rules.weekly() is True
    [rev] = h.db.query("SELECT * FROM outbound_message WHERE kind='rules:review'")
    text = rev["text"]
    assert "What I learned this week" in text
    assert f"{f1}. dentist: Dentist is Dr Ruiz at Clinica Norte" in text and "School closes" in text
    assert f"{note}. Maya: Maya has piano on Thursdays (learned)" in text
    assert f"{car}. Still true: Looking for a new car?" in text
    mk = rev["reply_markup"]
    # a stranger's tap does nothing
    await h.gw.handle_update(callback(h, btn(mk, f"Accept {f1}"), user=STRANGER))
    assert item(h, f1)["status"] == "pending"
    await h.gw.handle_update(callback(h, btn(mk, f"Accept {f1}")))
    assert (item(h, f1)["trust"], item(h, f1)["status"]) == ("confirmed", "active")
    await h.gw.handle_update(callback(h, btn(mk, f"Reject {f2}")))
    assert item(h, f2)["status"] == "forgotten" and item(h, f2)["text"] == ""
    await h.gw.handle_update(callback(h, btn(mk, f"Wrong {note}")))
    assert item(h, note)["status"] == "forgotten"
    await h.gw.handle_update(callback(h, btn(mk, f"Yes {car}")))
    assert item(h, car)["status"] == "active" and CO.open_proposals(h.db, P, SC) == []
    # the second tap on the same button finds nothing to do
    await h.gw.handle_update(callback(h, btn(mk, f"Accept {f1}")))
    assert item(h, f1)["status"] == "active"


async def test_review_waits_out_quiet_hours(h, monkeypatch):
    monkeypatch.setattr(RC.RulesDesk, "tz", property(lambda self: "UTC"))
    monkeypatch.setattr(
        RV, "review_time", lambda db, scope, tz: (6, datetime(2026, 1, 1, 22, 30).time(), "UTC")
    )
    await h.start()
    MEM.add_fact(h.db, P, SC, "fact", "school", "School closes on Nov 20", "external", "triage", "mail:2")
    h.clock.t = datetime(2026, 10, 25, 22, 35, tzinfo=UTC)  # inside 22:00-07:00
    assert await h.gw.rules.weekly() is False
    assert not h.db.query("SELECT 1 FROM outbound_message WHERE kind='rules:review'")


def test_review_lists_changes_trackers_and_attention(h):
    h.clock.t = T0
    now = h.db.now()
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO signal (caller, scope, owner, person, source, category, ref, title, urgency,"
            " decision, state, feedback, dedupe_key, created_at) VALUES ('shelly',?, 'owner', ?,"
            " 'mail', 'mail:bill', '1', 'Bill', 'now', 'push', 'sent', 'useful', 'k1', ?)",
            (SC, P, now),
        )
        c.execute(
            "INSERT INTO attention_weight (person, scope, category, useful, not_for_me, level_shift,"
            " updated_at) VALUES (?, ?, 'mail:promo', 0, 2, -1, ?)",
            (P, SC, now),
        )
        c.execute(
            "INSERT INTO tracker (caller, scope, owner, person, title, brief, sources, created_by,"
            " created_at, updated_at) VALUES ('shelly', ?, 'owner', ?, 'Vacations',"
            " 'track my vacations', '{}', 't', ?, ?)",
            (SC, P, now, now),
        )
    text, n = RV.build_review(h.db, SC, h.clock() + timedelta(hours=1), "UTC")
    assert n >= 1
    assert "Attention: pushed 1, useful 1, not for me 0; mail:promo demoted." in text
    assert "Vacations (generic" in text


# ---- expiry, preview, switches -----------------------------------------------------------------------


def test_unanswered_pending_facts_and_proposals_expire_at_30_days(h):
    h.clock.t = T0
    old = MEM.add_fact(h.db, P, SC, "fact", "school", "School closes on Nov 20", "external", "triage", "m")
    car = stated(h, "car", "Looking for a new car", kind="topic")
    CO.propose(h.db, P, SC, item(h, car), op="stale", origin="consolidate", caller="t")
    h.clock.t = T0 + timedelta(days=29)
    young = MEM.add_fact(h.db, P, SC, "fact", "dentist", "Dentist is Dr Ruiz", "external", "triage", "m2")
    assert LT.expire_hourly(h.service, h.clock()) == 0
    h.clock.t = T0 + timedelta(days=30, hours=1)
    assert LT.expire_hourly(h.service, h.clock()) == 2
    assert item(h, old)["status"] == "expired" and item(h, young)["status"] == "pending"
    assert CO.open_proposals(h.db, P, SC) == [] and item(h, car)["status"] == "active"
    # it runs from maintenance (hourly hook, no switch)
    assert any(x.name == "learn_expire" and x.switch is None for x in HK.HOOKS)


def test_preview_learn_writes_nothing_and_moves_no_cursor(h, monkeypatch, tmp_path, capsys):
    from agent_harbor import cli

    monkeypatch.setenv("HARBOR_ENGINE_STATE_DIR", str(tmp_path / "eng"))
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    h.clock.t = T0
    cid = conv(h, 40)
    his = talk(h, cid, ["Maya starts piano on Thursdays", "two", "three"])
    assert PV.filled("learn") and PV.filled("consolidate")
    assert cli.main(["awareness", "preview", "learn", "--conversation", str(cid)]) == 0
    capsys.readouterr()
    c = register(h)
    answer = {
        "candidates": [
            {
                "op": "add",
                "kind": "routine",
                "subject": "Maya",
                "text": "Maya has piano on Thursdays",
                "evidence_message_id": his[0],
            }
        ]
    }
    out0 = h.db.one("SELECT COUNT(*) FROM outbound_message")[0]
    run_one(h, c, monkeypatch, answer)
    files = list((h.cfg.logs_dir / "preview").glob("learn-*.txt"))
    assert len(files) == 1 and "Maya has piano on Thursdays" in files[0].read_text()
    assert h.db.one("SELECT COUNT(*) FROM memory_item")[0] == 0
    assert h.db.one("SELECT COUNT(*) FROM memory_event")[0] == 0
    assert h.db.one("SELECT COUNT(*) FROM engine_action")[0] == 0
    assert h.db.one("SELECT COUNT(*) FROM outbound_message")[0] == out0
    # the real step still finds the window (the preview is not a cursor)
    h.clock.advance(31 * 60)
    assert LT.learn_tick(h.service, h.clock()) == 1


def test_switches_off_nothing_runs(h, sw, monkeypatch):
    h.clock.t = T0
    cid = conv(h, 50)
    talk(h, cid, ["one line", "two lines", "three lines"])
    for i in range(10):
        learned(h, f"s{i}", f"Learned line {i}")
    sw.write_text(
        json.dumps({"attention_delivery": False, "summaries": False, "learn": False, "consolidate": False})
    )
    runner = HK.HookRunner(HK.state_path(h.cfg.home), "UTC", switches=SW.Switches(sw))
    h.clock.t = datetime(2026, 10, 26, 3, 31, tzinfo=UTC)
    ran = runner.run(h.service, h.clock())
    assert "learn" not in ran and "consolidate" not in ran and "learn_expire" in ran
    assert learn_tasks(h) == [] and LT.steps(h.db, "consolidate", P, SC) == []
    # a step queued before the switch went off: the lease says skip, the worker runs no model
    tid = LT.enqueue(h.service, P, SC, cid, 0, 999)
    with h.db.tx() as c:
        data = LT.preview_lease_data(c, PV.spec_of(h.db.task(tid)), h.clock())
    assert data == {"skip": "learn is switched off"}
    rep = EL.run(None, {"kind": "learn", "data": data, "model": "opus", "budget": {"model_ok": True}})
    assert rep["model_run"] is False and "switched off" in rep["text"]
    # and a result arriving while it is off stores nothing
    LT.preview_delivered(
        h.service,
        PV.spec_of(h.db.task(tid)),
        {"task_id": tid},
        True,
        {"text": json.dumps({"candidates": [{"op": "add"}]})},
    )
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE created_by LIKE 'learn:task:%'")[0] == 0


def test_worker_refuses_haiku_and_has_no_budget_gate():
    seen = {}

    def fake(cfg, system, prompt, schema, model, timeout_s, tick):
        seen["model"] = model
        return {"candidates": []}, 0.01

    old = EL.SESSION, EL.MEMORY_GATE
    EL.SESSION, EL.MEMORY_GATE = fake, (lambda: (True, ""))
    try:
        rep = EL.run(
            None,
            {
                "kind": "learn",
                "data": {"messages": [{"id": 1, "who": "him", "text": "x"}]},
                "model": "haiku",
                "budget": {"model_ok": True},
            },
        )
    finally:
        EL.SESSION, EL.MEMORY_GATE = old
    assert seen["model"] == "opus" and rep["model"] == "opus" and rep["model_run"] is True
