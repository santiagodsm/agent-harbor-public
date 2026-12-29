"""Fix 2026-10-28: triage consistency, seen_item.state, and the Sonnet-only model policy.

1. A proposal that contradicts triage's own relevance ("ignore") is rejected, in the worker's
   decide and again in the coordinator for the actions it performs itself (matters, asks).
2. seen_item.state carries the same outcome as mail_item.state (it was always 'new').
3. Model policy: triage and file enrichment never run on Haiku.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from test_email_path import (
    ACC,
    Claude,
    Helper,
    Store,
    _allow,
    _complete,
    _register,
    _report,
    _setup,
    _switch,
    pol,
)

from agent_harbor.engine import executor as X
from agent_harbor.engine import profile_path
from agent_harbor.engine import triage as T
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import runner_file_enrich as RFE

ACTS = [
    {"type": "matter_open", "item": "m1", "title": "Test email", "next_action_date": "2026-10-25"},
    {"type": "reminder", "item": "m1", "title": "Due now", "when": "2026-10-26"},
    {"type": "calendar_event", "item": "m1", "title": "Thing", "start": "2026-10-27", "all_day": True},
    {"type": "draft_reply", "item": "m1", "subject": "Re", "body": "ok"},
    {"type": "send_reply", "item": "m1", "subject": "Re", "body": "ok"},
    {"type": "ask", "item": "m1", "question": "Keep?", "options": ["yes", "no"]},
]


def _item(relevance, handoff=False):
    box = "Shelly" if handoff else "INBOX"
    return X.Item("m1", "<t@x>", ACC, box, "a@b.example", "A", "Test email", handoff, relevance=relevance)


# ---- 1. consistency -----------------------------------------------------------------------------


def test_ignore_item_gets_no_action_but_its_ignore_proposal_stands():
    props = [*ACTS, {"type": "ignore", "item": "m1", "reason": "test mail"}]
    ds = X.decide(props, [_item("ignore")], pol(calendar_writes=True))
    assert [(d.type, d.level) for d in ds] == [(p["type"], "reject") for p in ACTS] + [("ignore", "silent")]
    for d in ds[:-1]:
        assert d.reason == f"triage marked this item ignore; a {d.type} contradicts that"
        assert d.payload == {} and d.key == ""  # nothing to perform


@pytest.mark.parametrize("relevance", ["act", "info", None])
def test_act_info_and_unknown_relevance_keep_every_action(relevance):
    """Choice: "info" may still get reminders, events, matters, drafts and asks (soft line; the
    levels and caps still apply). None = a report from before the fix: unchanged behaviour."""
    ds = X.decide(ACTS, [_item(relevance)], pol(calendar_writes=True))
    assert all(d.level != "reject" for d in ds), [(d.type, d.reason) for d in ds]


def test_handoff_marked_ignore_still_opens_its_matter():
    ds = X.decide(ACTS[:1], [_item("ignore", handoff=True)], pol())
    assert ds[0].level == "tell"


def test_rejected_contradictions_do_not_use_up_per_item_or_reply_quotas():
    items = [
        _item("ignore"),
        X.Item("m2", "<u@x>", ACC, "INBOX", "c@d.example", "C", "Bill", relevance="act"),
    ]
    props = [{**p} for p in ACTS] * 2 + [
        {"type": "matter_open", "item": "m2", "title": "Pay bill"},
        {"type": "draft_reply", "item": "m2", "subject": "Re", "body": "ok"},
    ]
    ds = X.decide(props, items, pol(calendar_writes=True))
    assert [d.level for d in ds[-2:]] == ["tell", "silent"]


def test_worker_passes_triage_relevance_to_decide(tmp_path):
    from agent_harbor.worker.settings import WorkerConfig

    st = Store(tmp_path / "Mail")
    import time

    st.add(ACC, "INBOX", "<n1@x>", received=time.time() - 60, subject="Test email", body="hello")
    h = Helper(tmp_path / "h")
    cl = Claude(tmp_path / "c")
    when = (date.today() + timedelta(days=2)).isoformat()
    cl.answer(
        {
            "items": [{"item": "m1", "relevance": "ignore", "summary": "A test"}],
            "proposals": [
                {"type": "matter_open", "item": "m1", "title": "Test email"},
                {"type": "reminder", "item": "m1", "title": "Due now", "when": when},
            ],
        }
    )
    s = W.EngineSettings(
        state_dir=tmp_path / "state",
        helper=h.path,
        allowlist=_allow(tmp_path),
        mail_root=st.root,
        memory_gate=False,
        connectors=_switch(tmp_path, reminders=True),
    )
    eng = {
        "mode": "watch",
        "job_id": 1,
        "run_id": 1,
        "config": {"accounts": [ACC]},
        "cursor": {"last_rowid": 0, "file_id": None, "since": None},
        "seen": [],
        "connectors": {},
    }
    res = W.run_engine_task(
        WorkerConfig(claude_bin=str(cl.path)), {"task_id": 5, "engine": eng}, "Shelly", settings=s
    )
    assert res.ok, res.error
    rep = json.loads(res.result)["engine"]
    assert [(d["type"], d["level"]) for d in rep["decisions"]] == [
        ("matter_open", "reject"),
        ("reminder", "reject"),
    ]
    assert rep["effects"] == [] and h.calls() == []  # no reminder was written
    assert T.DEFAULT_MODEL == "sonnet"
    assert cl.log()["argv"][cl.log()["argv"].index("--model") + 1] == "sonnet"


async def test_coordinator_rejects_a_matter_for_an_ignored_item_from_an_old_worker(tmp_path):
    """A worker on older code (no relevance in decide) still sends matter_open: the coordinator,
    which opens matters itself, records it as rejected and opens nothing."""
    h, store, jid, eng = _setup(tmp_path)
    await h.start()
    h.clock.advance(600)
    eng.tick()
    c = _register(h, {W.ENGINE_CAPABILITY: True})
    lease = c.post("/v1/lease/next").json()["task"]
    rep = _report(lease["engine"], [{"type": "matter_open", "item": "m1", "title": "Test email"}])
    assert rep["decisions"][0]["level"] == "tell"  # old worker: no relevance check
    rep["triage"]["items"][0]["relevance"] = "ignore"
    _complete(c, lease, rep)
    act = h.db.one("SELECT * FROM engine_action WHERE type='matter_open'")
    assert act["state"] == "rejected" and act["decision"] == "reject"
    assert act["reason"] == "triage marked this item ignore; a matter_open contradicts that"
    assert h.service.email.matters.matters == {}
    assert h.db.one("SELECT COUNT(*) FROM audit_event WHERE operation='engine.rejected'")[0] == 1


# ---- 2. seen_item.state ---------------------------------------------------------------------------


async def test_seen_item_state_matches_mail_item_and_first_outcome_wins(tmp_path):
    h, store, jid, eng = _setup(tmp_path)
    await h.start()
    h.clock.advance(600)
    eng.tick()
    c = _register(h, {W.ENGINE_CAPABILITY: True})
    lease = c.post("/v1/lease/next").json()["task"]
    _complete(c, lease, _report(lease["engine"], []))
    q = (
        "SELECT s.external_id, s.state, m.state FROM seen_item s"
        " LEFT JOIN mail_item m USING (item_id) ORDER BY 1"
    )
    assert [tuple(r) for r in h.db.query(q)] == [
        ("<n1@x>", "triaged", "triaged"),
        ("<p@x>", "filtered", "filtered"),
    ]
    # next run: the same email handed over (Shelly) plus a baseline id; the INBOX row keeps 'triaged'
    h.clock.advance(600)
    eng.tick()
    lease2 = c.post("/v1/lease/next").json()["task"]
    rep = _report(lease2["engine"], [])
    rep["messages"] = [
        {
            **rep["messages"][0],
            "mailbox": "Shelly",
            "seen_keys": ["<n1@x>", "shelly:<n1@x>"],
            "state": "no_body",
        },
        {"message_id": "<old@x>", "seen_keys": ["<old@x>"], "account": ACC, "state": "baseline"},
    ]
    _complete(c, lease2, rep)
    states = {r[0]: r[1] for r in h.db.query("SELECT external_id, state FROM seen_item")}
    assert states == {
        "<n1@x>": "triaged",
        "shelly:<n1@x>": "no_body",
        "<p@x>": "filtered",
        "<old@x>": "baseline",
    }
    assert h.db.one("SELECT COUNT(*) FROM seen_item WHERE state='new'")[0] == 0


# ---- 3. model policy ------------------------------------------------------------------------------


def test_triage_never_runs_haiku():
    for asked, got in (("haiku", "sonnet"), ("", "sonnet"), ("sonnet", "sonnet"), ("opus", "opus")):
        cmd = T.build_command("/x/claude", asked)
        assert cmd[cmd.index("--model") + 1] == got
    assert not hasattr(T, "DEFAULT_BUDGET_USD")  # task 0143b: no per-run dollar cap
    # an old HARBOR_ENGINE_TRIAGE_MODEL=haiku is read as is and mapped when the command is built
    assert W.EngineSettings.from_env({"HARBOR_ENGINE_TRIAGE_MODEL": "haiku"}).triage_model == "haiku"
    assert profile_path.settings({"model": "haiku"})["model"] == "sonnet"


def test_enrich_worker_runs_an_old_haiku_request_on_sonnet(tmp_path):
    data = {"v": 1, "request_id": 3, "file_id": 9, "mode": "text", "model": "haiku", "categories": ["Home"]}
    try:
        req = RFE.parse_request(data, 3, 9, tmp_path)
    except RFE.BadRequest as e:  # a text request needs its text file; the model check comes first
        assert "model" not in str(e)
    else:
        assert req["model"] == "sonnet"
    with pytest.raises(RFE.BadRequest, match="bad mode or model"):
        RFE.parse_request({**data, "model": "gpt"}, 3, 9, tmp_path)
    assert RFE.MODELS == ("sonnet", "opus")  # task 0077: design 8A.1 (Sonnet or Opus, never Haiku)


def test_coordinator_shelly_name_matches_the_mail_store():
    from agent_harbor.connectors import mail_store
    from agent_harbor.engine import email_path

    assert email_path.MS_SHELLY == mail_store.SHELLY  # copied to keep Rule 1 (no subprocess import)
