"""Round 2 integration (task 0118): M2's proposed replies get M4's real [Send] [Edit] [No] card
(item a). Item b is in test_round2_tracker_0118.py.

Offline: the Harness coordinator, no helper, no chat.db, no model. The card is posted on a chat
task for the Mac mini worker; the coordinator itself never sends (Rule 1).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from phase1_helpers import AUTH
from test_ask_tool import the_ask
from test_messages_send_m4 import ANDY, P_, SCOPE, now_harness

from agent_harbor import ask
from agent_harbor import messages as TX
from agent_harbor import messages_card as MC
from agent_harbor.awareness import switches as SW
from agent_harbor.gateway.texts_command import TextsDesk


@pytest.fixture(autouse=True)
def _on(tmp_path, monkeypatch):
    p = tmp_path / "awareness.json"
    off = {"attention_delivery": False, "summaries": False, "learn": False, "consolidate": False}
    off.update({k: False for k in SW.NIGHT_0099})
    off.update(messages_send=True, action_tracker=True)
    p.write_text(json.dumps(off))
    SW.set_path(p)
    monkeypatch.setenv("HARBOR_ENGINE_CONNECTORS", str(tmp_path / "engine-connectors.json"))
    monkeypatch.setattr(TX, "_quiet", lambda *a, **k: False)
    yield p
    SW.set_path(None)


# ---- a: triage reply -> a real card ---------------------------------------------------------------------


def _chat_and_proposal(h, body="Sí, yo paso por ellos") -> tuple[int, int]:
    now = h.db.now()
    cur = h.db.conn.execute(
        "INSERT INTO text_chat (caller, scope, owner, person, chat_guid, kind, service, participants,"
        " needs_reply_since, created_at, updated_at)"
        " VALUES ('shelly', ?, ?, ?, ?, 'direct', 'iMessage', ?, ?, ?, ?)",
        (SCOPE, P_, P_, f"iMessage;-;{ANDY}", json.dumps([ANDY]), now, now, now),
    )
    chat_id = int(cur.lastrowid)
    payload = {"chat_ref": chat_id, "to": ANDY, "chat": "", "body": body}
    cur = h.db.conn.execute(
        "INSERT INTO engine_action (caller, scope, owner, origin, type, payload, payload_hash,"
        " idempotency_key, decision, state, created_at, updated_at)"
        " VALUES ('shelly', ?, ?, 'job', 'text_reply', ?, 'h', ?, 'ask', 'proposed', ?, ?)",
        (SCOPE, P_, json.dumps(payload), f"k-{chat_id}", now, now),
    )
    h.db.conn.commit()
    return chat_id, int(cur.lastrowid)


def _labels(h, ask_id: int) -> list[str]:
    oid = h.db.one("SELECT outbound_id FROM ask_request WHERE ask_id=?", (ask_id,))[0]
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE id=?", (oid,))[0]
    return [b["text"] for row in json.loads(markup)["inline_keyboard"] for b in row]


def test_triage_reply_posts_a_real_send_edit_no_card_on_a_parked_chat_task(tmp_path):
    h = now_harness(tmp_path)
    chat_id, aid = _chat_and_proposal(h)
    TX.tick(h.service, datetime.now(UTC))
    a = the_ask(h)
    assert a is not None and a["send_action"] == MC.ACTION and a["kind"] == "approval"
    assert _labels(h, a["ask_id"])[:3] == ["Send", "Edit", "No"]
    t = h.db.task(a["task_id"])
    assert t["kind"] == "chat" and t["status"] == "waiting_for_approval"
    assert t["target_agent"] == "mini-worker"
    assert "Sí, yo paso" not in t["prompt"]  # the T3-derived body lives only in the hashed card
    res = json.loads(h.db.one("SELECT result FROM engine_action WHERE action_id=?", (aid,))[0])
    assert res["card"]["task_id"] == a["task_id"] and res["card"]["parked"]
    assert "card posted" in TX.list_text(h.db, P_, SCOPE)[0]
    # once only
    TX.tick(h.service, datetime.now(UTC))
    assert h.db.one("SELECT count(*) FROM ask_request")[0] == 1
    # [Send]: the task resumes on the worker with the exact harbor-messages command; nothing ran here
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert ok
    assert h.db.task(a["task_id"])["status"] == "queued"
    prompt = ask.resume_prompt(the_ask(h), t["prompt"])
    assert f"harbor-messages send --approval {ask.send_approval_id(a['ask_id'])}\n" in prompt
    assert "Sí, yo paso" not in prompt  # review r2 should-fix 8: the body is never in a prompt


def test_answered_on_the_phone_cancels_the_posted_card(tmp_path):
    h = now_harness(tmp_path)
    chat_id, aid = _chat_and_proposal(h)
    TX.tick(h.service, datetime.now(UTC))
    a = the_ask(h)
    with h.db.tx() as c:
        TX.close_reply(c, P_, SCOPE, chat_id, h.db.now(), outbound_at=h.db.now())
    assert h.db.task(a["task_id"])["status"] == "cancelled"
    assert h.db.one("SELECT state FROM engine_action WHERE action_id=?", (aid,))[0] == "rejected"
    note, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert not ok and "no longer waiting" in note


def test_refused_reply_parks_nothing_and_leaves_no_runnable_task(tmp_path):
    h = now_harness(tmp_path)
    _, aid = _chat_and_proposal(h, body="x" * 1200)  # over M4's body cap
    TX.tick(h.service, datetime.now(UTC))
    assert h.db.one("SELECT count(*) FROM ask_request")[0] == 0
    assert h.db.one("SELECT count(*) FROM task WHERE status='queued'")[0] == 0
    assert h.db.one("SELECT state FROM engine_action WHERE action_id=?", (aid,))[0] == "rejected"


def test_texts_reply_command_posts_the_same_card(tmp_path):
    h = now_harness(tmp_path)
    chat_id, _ = _chat_and_proposal(h)

    class _GW:
        service = h.service

    out = TextsDesk(_GW()).handle(P_, SCOPE, f"reply {chat_id} Ya voy")
    assert "Card posted" in out, out
    a = the_ask(h)
    assert json.loads(a["action"])[MC.KEY]["body"] == "Ya voy"
    assert h.db.task(a["task_id"])["status"] == "waiting_for_approval"


# ---- c: one helper build for H1 (1.5 mail and text actions) and S1b (1.6 alarms) ------------------------


def test_one_helper_build_covers_mail_actions_texts_and_alarms():
    import plistlib
    from pathlib import Path

    from agent_harbor import harbor_mac as HM

    src = Path(__file__).resolve().parents[1] / "tools" / "harbor-mac"
    plist = plistlib.loads((src / "Info.plist").read_bytes())
    v = tuple(int(x) for x in plist["CFBundleShortVersionString"].split("."))
    assert v >= HM.ALARMS_VERSION >= HM.MIN_ACTIONS_VERSION
    swift = (src / "Sources" / "main.swift").read_text()
    for part in ('"mail junk"', '"mail unblock"', '"mail delete"', '"messages send"', "--alarms"):
        assert part in swift, part


# ---- d: preview-step and Ask-expiry failures write their run_failure row ---------------------------------


def test_failed_preview_step_writes_one_record_only_failure_row(tmp_path):
    from agent_harbor.awareness import preview as PV
    from agent_harbor.engine.email_path import MINI

    h = now_harness(tmp_path)
    conv = int(h.db.conversation_for(AUTH, None, None, "General", MINI)["conversation_id"])
    spec = {PV.SPEC_KEY: "brief", "args": {}, "deliver": PV.DELIVER, "person": P_, "scope": SCOPE,
            "caller": "shelly"}
    tid = h.db.create_task(conv, json.dumps(spec), MINI, kind="chat", capability_class=PV.PREVIEW_CLASS)
    info = {"task_id": tid, "execution_id": None, "conversation_id": conv, "kind": "chat"}
    h.service.on_complete(MINI, info, False, None, "boom")
    rows = h.db.query("SELECT origin, status, rerun_task_id FROM run_failure WHERE task_id=?", (tid,))
    assert len(rows) == 1 and rows[0]["origin"] == "preview" and rows[0]["rerun_task_id"] is None
    assert h.db.one("SELECT count(*) FROM task")[0] == 1  # no replan, no diagnosis step


async def test_expired_question_writes_a_failure_row(tmp_path):
    from phase1_helpers import Harness
    from test_ask_tool import parked_task

    h = Harness(tmp_path)
    tid, _, _ = await parked_task(h)
    h.clock.advance(ask.DEFAULT_TTL_S + 1)
    h.service.maintenance()
    assert h.db.task(tid)["status"] == "failed"
    rows = h.db.query("SELECT error_text FROM run_failure WHERE task_id=?", (tid,))
    assert len(rows) == 1 and "expired unanswered" in (rows[0]["error_text"] or "")
