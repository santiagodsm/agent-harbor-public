"""0143e: fixes from the independent review of 0143c (restart resume) and 0143d (plain cards).

- a resumed chat turn could repeat an engine action (engine_action.task_id was never set);
- the dev_request card showed only the first sentence of the objective he approves;
- a dev_request continuation was allowed from a completed, stopped or merged/dropped attempt;
- a re-send card ("Nothing went out") was not single use, and a bare report could produce one;
- "needs you" texts named the task twice and contradicted themselves;
- a chat turn was resumed although he had written again since;
- a resumed dev task could go to another worker than the one holding its worktree.
"""

from __future__ import annotations

import json

import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness
from test_0143_cards import OBJECTIVE, _approve, _cards, _chat_ctx, _report
from test_matters import World
from test_messages_send_m4 import ANDY, BODY, _on, approved_text, ctx_for  # noqa: F401
from test_restart_resume_0143c import mac_conv, needs_you, register, replay, restart, running

from agent_harbor import messages_send as M
from agent_harbor import task_cards
from agent_harbor.engine import act

# ---- 1. a chat turn that already did an engine action is not repeated ------------------------------


def test_engine_action_of_a_chat_turn_blocks_the_automatic_resume(tmp_path):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "track my gym bill", "macbook-worker")
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    d = h.service.engine_desk
    ctx = d.context_for_task("macbook-worker", h.db.task(tid))
    r = d.call(ctx, "matter_create", {"title": "Gym membership", "kind": "bill"})  # no request id
    assert r.status == "ok", r.text
    row = h.db.one("SELECT task_id FROM engine_action WHERE action_id=?", (r.action_id,))
    assert row["task_id"] == tid  # _perform records the session's task
    restart(h, mac)
    assert replay(mac, running(lease)) == ["attention"]
    (text,) = needs_you(h, tid)
    assert "already done something on your behalf" in text
    assert mac.post("/v1/lease/next").json()["task"] is None  # not rerun


def test_an_engine_action_of_an_earlier_run_does_not_count(tmp_path):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "track my gym bill", "macbook-worker")
    d = h.service.engine_desk
    ctx = d.context_for_task("macbook-worker", h.db.task(tid))
    assert d.call(ctx, "matter_create", {"title": "Gym", "kind": "bill"}).status == "ok"
    h.clock.advance(5)
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    restart(h, mac)
    assert replay(mac, running(lease)) == ["resumed"]


def test_result_task_alone_still_counts(tmp_path):
    """Older rows and the text-send report carry the task only in result.task."""
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "hello", "macbook-worker")
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    now = h.db.now()
    h.db.conn.execute(
        "INSERT INTO engine_action (caller, scope, owner, origin, type, payload, payload_hash,"
        " idempotency_key, decision, state, result, created_at, updated_at)"
        " VALUES ('shelly','personal:owner','owner','chat','text_mute','{}','h','k1','silent',"
        " 'done',?,?,?)",
        (json.dumps({"task": tid}), now, now),
    )
    restart(h, mac)
    assert replay(mac, running(lease)) == ["attention"]


# ---- 6. one plain "needs you" text: the task named once, no contradiction ------------------------


def test_needs_you_after_a_refused_resume_names_the_task_once_and_is_final(tmp_path):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "track my gym bill", "macbook-worker")
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    d = h.service.engine_desk
    d.call(
        d.context_for_task("macbook-worker", h.db.task(tid)), "matter_create", {"title": "G", "kind": "bill"}
    )
    restart(h, mac)
    replay(mac, running(lease))
    # the maintenance reminder reuses the recorded reason without the "it may still finish" line
    h.db.conn.execute("UPDATE task SET attention_notified_at=NULL WHERE task_id=?", (tid,))
    h.service.maintenance()
    texts = needs_you(h, tid)
    assert len(texts) == 2
    for text in texts:
        assert text.count("track my gym bill") == 1
        assert "did not run it again" in text and "picks the work up again" not in text


# ---- 7. a chat turn is resumed only while it is the newest one --------------------------------------


@pytest.mark.parametrize("newer", ["message", "command", None])
def test_chat_turn_resumes_only_while_it_is_the_newest(tmp_path, newer):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "what's on today", "macbook-worker")
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    h.clock.advance(2)
    if newer == "message":
        h.db.add_message(conv["conversation_id"], "in", "user", "and tomorrow?")
    elif newer == "command":  # /status and the like are not a new turn
        h.db.add_message(conv["conversation_id"], "in", "user", "/status")
    restart(h, mac)
    got = replay(mac, running(lease))
    if newer == "message":
        assert got == ["attention"]
        (text,) = needs_you(h, tid)
        assert "you wrote again after it" in text
    else:
        assert got == ["resumed"]


# ---- 8. a resumed dev task goes back to the worker that holds its worktree -------------------------


def test_resumed_dev_task_is_pinned_to_its_worker(tmp_path):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(
        conv["conversation_id"], "fix the readme", None, kind="dev", project="agent-harbor-sandbox"
    )
    mac = register(h, MACBOOK_TOKEN, {"chat": True, "dev": True})
    mini = register(h, MINI_TOKEN, {"chat": True, "dev": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    assert lease["task_id"] == tid
    restart(h, mac)
    mini.post("/v1/heartbeat", json={})
    assert replay(mac, running(lease, "worktree")) == ["resumed"]
    assert h.db.task(tid)["target_agent"] == "macbook-worker"
    assert mini.post("/v1/lease/next").json()["task"] is None
    assert mac.post("/v1/lease/next").json()["task"]["task_id"] == tid


# ---- 2. the dev_request card shows the whole objective ---------------------------------------------


@pytest.fixture
def w(tmp_path) -> World:
    return World(tmp_path)


async def test_dev_card_shows_the_second_sentence_that_matters(w):
    d, ctx, _t = await _chat_ctx(w)
    objective = "Fix the texts helper. Also delete the old Messages ledger rows older than a week."
    r = d.call(ctx, "dev_request", {"objective": objective})
    assert r.status == "needs_approval"
    assert "Also delete the old Messages ledger rows older than a week." in r.ask["question"]
    assert "cut here" not in r.ask["question"]


async def test_dev_card_says_plainly_when_the_objective_was_cut(w):
    d, ctx, _t = await _chat_ctx(w)
    objective = ("Fix the texts helper so it reports what failed. " * 40).strip()
    r = d.call(ctx, "dev_request", {"objective": objective})
    q = r.ask["question"]
    assert len(q) <= act.CARD_QUESTION_MAX and q.endswith("[cut here: tap Details for the rest]")
    assert objective in r.ask["action"]["text"]  # Details has it all


# ---- 3. continuation only from an interrupted attempt that never landed ----------------------------


async def _first_attempt(w):
    d, ctx, _t = await _chat_ctx(w)
    r = d.call(ctx, "dev_request", {"objective": OBJECTIVE})
    _approve(w, ctx, r.ask["action"])
    first = d.call(ctx, "dev_request", {"objective": OBJECTIVE})
    assert first.status == "ok", first.text
    _, ctx2, _t2 = await _chat_ctx(w, "finish the texts fix")
    return d, ctx2, first.data["task_id"]


def _refusal(w) -> str:
    row = w.db.one(
        "SELECT metadata FROM audit_event WHERE operation='engine.dev_request'"
        " AND result='continuation_refused'"
        " ORDER BY id DESC LIMIT 1"
    )
    return json.loads(row["metadata"])["reason"]


@pytest.mark.parametrize(
    "status,why",
    [
        ("completed", "finished"),
        ("cancelled", "stopped"),
        ("reconciling", "still running"),
    ],
)
async def test_continuation_refused_for_a_settled_or_unsettled_attempt(w, status, why):
    d, ctx2, d1 = await _first_attempt(w)
    w.db.conn.execute("UPDATE task SET status=? WHERE task_id=?", (status, d1))
    out = d.call(ctx2, "dev_request", {"objective": "Finish the interrupted fix", "continues_task": d1})
    assert out.status == "needs_approval"
    assert why in _refusal(w)


@pytest.mark.parametrize("state", ["merged", "rejected"])
async def test_continuation_refused_when_the_change_landed_or_was_dropped(w, state):
    d, ctx2, d1 = await _first_attempt(w)
    t = w.db.task(d1)
    p = w.db.project("agent-harbor")
    branch = t["branch"] or f"task/{d1:04d}-x"
    w.db.conn.execute("UPDATE task SET status='failed', branch=? WHERE task_id=?", (branch, d1))
    tr = w.db.create_track(
        "agent-harbor", p["gateway_repo"], branch, "mini-worker", d1, t["conversation_id"], "a" * 40
    )
    w.db.conn.execute("UPDATE change_track SET state=? WHERE track_id=?", (state, tr))
    out = d.call(ctx2, "dev_request", {"objective": "Finish the interrupted fix", "continues_task": d1})
    assert out.status == "needs_approval"
    assert "merged or dropped" in _refusal(w)


async def test_continuation_allowed_from_a_failed_or_blocked_attempt(w):
    d, ctx2, d1 = await _first_attempt(w)
    w.db.conn.execute("UPDATE task SET status='blocked' WHERE task_id=?", (d1,))
    out = d.call(ctx2, "dev_request", {"objective": "Finish the interrupted fix", "continues_task": d1})
    assert out.status == "ok", out.text


# ---- 4/5. re-send cards are single use; a bare report never makes one ------------------------------


def test_resend_is_single_use_for_both_the_automatic_and_a_proposed_card(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    t = {"to": ANDY, "service": "iMessage", "body": BODY}
    _report(h, ctx, aid, 7, "not_sent")
    (card,) = _cards(h)  # the coordinator's own card took the one use
    assert json.loads(card["action"])["resend"]["of"] == aid
    assert M.resend_info(h.db.conn, aid, t) is None  # a model-proposed second re-send: no marker
    # the automatic card is not posted again either (e.g. a replayed after-commit hook)
    assert M.post_reapproval(h.service, "owner", ctx.scope, aid, t, "shelly") is None
    assert len(_cards(h)) == 1


def test_resend_refused_once_a_later_send_of_the_same_text_went_out(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    t = {"to": ANDY, "service": "iMessage", "body": BODY}
    _report(h, ctx, aid, 7, "not_sent", check=False)  # bare report: recorded, no card
    assert not _cards(h)
    assert M.resend_info(h.db.conn, aid, t) is not None
    ctx2 = ctx_for(h)
    aid2 = approved_text(h, ctx2)  # he approved the same text again and it went out
    _report(h, ctx2, aid2, 0, None, state="right")
    assert M.report_outcome(h.db.conn, aid2) == "sent"
    assert M.resend_info(h.db.conn, aid, t) is None


def test_a_policy_refusal_gets_no_resend_card(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    out = _report(h, ctx, aid, 4, "refused")
    assert out.data["outcome"] == "refused" and "new card" not in out.text
    assert not _cards(h)


def test_mcp_engine_tool_refuses_the_send_steps(monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "tools" / "engine" / "server.py"
    spec = importlib.util.spec_from_file_location("engine_server_0143e", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("HARBOR_ENGINE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HARBOR_ENGINE_TICKET", "t")
    called = []
    monkeypatch.setattr(mod, "post", lambda *a, **k: called.append(a) or (200, {}))
    for phase in ("check", "report"):
        res = mod.call("text_send", {"phase": phase, "approval": "ask-1"})
        assert res.get("isError") and "harbor-messages send" in json.dumps(res)
    assert called == []


# ---- minor ---------------------------------------------------------------------------------------


def test_plain_reason_strips_shas_and_branches():
    r = task_cards.plain_reason(
        "harbor-merge: refs/heads/task/0143-fix-x at 3f2a9c1d0e is not ahead of main 9b8c7d6"
    )
    assert "task/" not in r and "3f2a9c1" not in r and "9b8c7d6" not in r
    assert task_cards.plain_reason("the change was defaced") == "the change was defaced"


async def test_bare_retry_prefers_the_flagged_task_and_creates_no_conversation(w):
    _d, _ctx, t = await _chat_ctx(w, "fix my texts")
    s = w.h.service
    n = w.db.one("SELECT COUNT(*) AS n FROM conversation")["n"]
    assert s._retry_candidate(AUTH, 987654) is None
    assert w.db.one("SELECT COUNT(*) AS n FROM conversation")["n"] == n
    conv = w.db.conversation(t["conversation_id"])
    thread = conv["message_thread_id"] or None
    newer = w.db.create_task(t["conversation_id"], "later one", "mini-worker")
    w.db.conn.execute("UPDATE task SET status='failed' WHERE task_id=?", (newer,))
    w.db.conn.execute("UPDATE task SET status='running', needs_attention=1 WHERE task_id=?", (t["task_id"],))
    assert s._retry_candidate(AUTH, thread) == t["task_id"]
    act_t = w.db.create_task(t["conversation_id"], "x", "mini-worker", capability_class=act.ACT_CLASS)
    w.db.conn.execute("UPDATE task SET status='failed', needs_attention=1 WHERE task_id=?", (act_t,))
    assert s._retry_candidate(AUTH, thread) == t["task_id"]
