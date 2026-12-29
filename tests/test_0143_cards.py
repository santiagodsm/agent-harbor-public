"""Task 0143 (items B, D, H): plain approval and status cards, the re-approval card after a failed
send, the agents' read path to outbound texts, and the ask rules.

Regressions of 2026-11-16:
- a dev_request approval card showed "Exact engine: {json}", "decision 10" and an objective cut
  mid-word; status notices showed "/retry 13852", "task 13871" and branch names;
- every continuation of an approved code change (worker restart, replan) asked him again;
- an approved text failed in the Messages helper before anything was sent; the approval was used,
  Shelly asked "Should I try again?" and Pilot later said "I don't have a copy of that text";
- an approval question said "approve B?" without saying what B was.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from phase1_helpers import AUTH
from test_matters import World
from test_messages_send_m4 import ANDY, BODY, P_, SCOPE, _on, approved_text, ctx_for  # noqa: F401

from agent_harbor import ask, task_cards
from agent_harbor import messages_card as MC
from agent_harbor import messages_send as M
from agent_harbor.engine import act
from agent_harbor.prompts import persona_template

# ---- B: the dev_request approval card is plain words + buttons ---------------------------------------

OBJECTIVE = (
    "Fix sending texts from the Mac mini. `harbor-messages send --approval ask-29` failed with "
    "messages_script_failed, and `harbor-messages status` fails the same way: the helper gets -10000."
)


@pytest.fixture
def w(tmp_path) -> World:
    return World(tmp_path)


async def _chat_ctx(w: World, text: str = "please fix my texts"):
    await w.h.start()
    if w.db.project("agent-harbor") is None:
        w.db.register_project("agent-harbor", "agent-harbor")
    w.open()
    await w.desk.deliver()
    await w.h.gw.handle_update(w.message(text, w.thread()))
    t = w.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    d = w.h.service.engine_desk
    return d, d.context_for_task("mini-worker", t), t


def _approve(w: World, ctx, action: dict) -> int:
    """The owner approved exactly that call (as AskDesk.answer records it, with answered_at)."""
    now = w.db.now()
    cur = w.db.conn.execute(
        "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, scope, kind, question,"
        " payload_hash, action_hash, status, answer_choice, answered_by, answered_at, created_at, expires_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ctx.task_id,
            ctx.conversation_id,
            "mini-worker",
            "shelly",
            ctx.scope,
            "approval",
            "ok?",
            "x" * 64,
            ask.action_hash(action["tool"], action["text"]),
            "answered",
            "approve",
            f"telegram:{AUTH}",
            now,
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


async def test_dev_request_card_is_plain_with_details_button(w):
    d, ctx, t = await _chat_ctx(w)
    r = d.call(ctx, "dev_request", {"objective": OBJECTIVE})
    assert r.status == "needs_approval"
    q, why = r.ask["question"], r.ask["why"]
    # 0143e: the whole objective (what he approves), never only its first sentence
    assert q == f"Shelly wants to start a code change to agent-harbor. What it will do:\n\n{OBJECTIVE}"
    assert "decision" not in why and "{" not in q and "which needs your OK" not in q
    assert not q.rstrip(".").endswith(" co")  # never cut mid-word
    # parked like a real run: the card is 1-3 plain sentences and the buttons
    assert w.h.service.asks.park(
        "mini-worker", {"task_id": t["task_id"], "execution_id": None}, {"ask": r.ask}
    )
    row = w.db.one("SELECT * FROM ask_request ORDER BY ask_id DESC LIMIT 1")
    out = w.db.one("SELECT * FROM outbound_message WHERE id=?", (row["outbound_id"],))
    for hidden in ("Exact engine", '{"args"', "decision 10", "task 0"):
        assert hidden not in out["text"], hidden
    assert not re.search(rf"\b{t['task_id']}\b", out["text"].replace(OBJECTIVE, ""))
    assert "Details shows the exact request" in out["text"]
    labels = [b["text"] for line in json.loads(out["reply_markup"])["inline_keyboard"] for b in line]
    assert labels == ["Approve", "Reject", "Details", "Stop the task"]
    # [Details] posts the exact call; the card stays pending (it is not an answer)
    n = len(w.db.outbound())
    note, ok = w.h.service.asks.answer(AUTH, AUTH, "private", row["ask_id"], "d", row["payload_hash"][:12])
    assert not ok and "Details" in note
    (posted,) = w.db.outbound()[n:]
    assert '"objective"' in posted["text"] and "dev_request" in posted["text"]
    assert w.db.one("SELECT status FROM ask_request WHERE ask_id=?", (row["ask_id"],))["status"] == "pending"
    # a stranger or a wrong hash gets nothing
    assert (
        w.h.service.asks.answer(999, 999, "private", row["ask_id"], "d", row["payload_hash"][:12])[1] is False
    )
    note, _ = w.h.service.asks.answer(AUTH, AUTH, "private", row["ask_id"], "d", "0" * 12)
    assert note == "No details for this card." and len(w.db.outbound()) == n + 1


# ---- B: an approved code change covers its continuation ---------------------------------------------


async def test_continuation_of_an_approved_change_needs_no_second_ask(w):
    d, ctx, t = await _chat_ctx(w)
    r = d.call(ctx, "dev_request", {"objective": OBJECTIVE})
    root = _approve(w, ctx, r.ask["action"])
    first = d.call(ctx, "dev_request", {"objective": OBJECTIVE})
    assert first.status == "ok", first.text
    d1 = first.data["task_id"]
    # the first attempt is still running: a continuation is refused (asks him instead)
    _, ctx2, _t2 = await _chat_ctx(w, "finish the texts fix")
    cont = {
        "objective": "Finish the Messages send fix that was interrupted (earlier task)",
        "continues_task": d1,
    }
    assert d.call(ctx2, "dev_request", cont).status == "needs_approval"
    # cut off and not settled (reconciling): it may still finish or resume -> asks (0143e)
    w.db.conn.execute("UPDATE task SET status='reconciling' WHERE task_id=?", (d1,))
    assert d.call(ctx2, "dev_request", cont).status == "needs_approval"
    # the attempt failed before it landed -> continued without asking
    w.db.conn.execute("UPDATE task SET status='failed' WHERE task_id=?", (d1,))
    ok = d.call(ctx2, "dev_request", cont)
    assert ok.status == "ok", ok.text
    d2 = ok.data["task_id"]
    assert ok.data["continues_task"] == d1 and ok.data["approved_by_ask"] == root
    prompt = w.db.task(d2)["prompt"]
    # the APPROVED objective is the work; the new words are fenced notes only
    assert OBJECTIVE in prompt and "Notes from the agent" in prompt and "Finish the Messages" in prompt
    audit = w.db.one("SELECT * FROM audit_event WHERE operation='engine.dev_request' AND result='continued'")
    meta = json.loads(audit["metadata"])
    assert meta["continues_task"] == d1 and meta["approved_by_ask"] == root
    # one continuation per attempt: continuing d1 again asks him
    assert d.call(ctx2, "dev_request", cont).status == "needs_approval"
    # an exact retry of the same objective continues the chain once d2 stopped too
    w.db.conn.execute("UPDATE task SET status='failed' WHERE task_id=?", (d2,))
    again = d.call(ctx2, "dev_request", {"objective": OBJECTIVE})
    assert (
        again.status == "ok" and again.data["continues_task"] == d2 and again.data["approved_by_ask"] == root
    )
    d3 = again.data["task_id"]
    # similar but not identical words never match (no fuzzy matching)
    w.db.conn.execute("UPDATE task SET status='failed' WHERE task_id=?", (d3,))
    assert d.call(ctx2, "dev_request", {"objective": OBJECTIVE + " Also X."}).status == "needs_approval"
    # an unknown or unapproved task number never continues
    assert d.call(ctx2, "dev_request", {**cont, "continues_task": t["task_id"]}).status == "needs_approval"
    # the approval covers 72 h only
    w.h.clock.advance(act.DEV_CONTINUE_WINDOW_S + 60)
    assert d.call(ctx2, "dev_request", {**cont, "continues_task": d3}).status == "needs_approval"


# ---- B: status notices without task numbers ------------------------------------------------------------


async def test_needs_you_notice_is_plain_and_its_buttons_do_the_commands(w):
    _d, _ctx, t = await _chat_ctx(w, "fix my texts")
    tid = t["task_id"]
    w.db.conn.execute("UPDATE task SET status='reconciling' WHERE task_id=?", (tid,))
    w.h.service._ask(tid, "outcome unknown: the worker restarted mid-run; last checkpoint: worktree")
    row = w.db.one("SELECT * FROM outbound_message WHERE text LIKE '%Needs you%' ORDER BY id DESC")
    assert f"“{task_cards.what(t['prompt'])}”" in row["text"] and "machine restarted" in row["text"]
    for hidden in ("/retry", str(tid), "checkpoint", "task "):
        assert hidden not in row["text"], hidden
    tb = w.h.gw.task_buttons
    assert tb.tap(AUTH, AUTH, "private", None, task_cards.callback("d", tid)) == ("Details below.", False)
    assert f"{tid:04d}" in w.db.one("SELECT text FROM outbound_message ORDER BY id DESC")["text"]
    assert tb.tap(999, 999, "private", None, task_cards.callback("r", tid))[0] == "Unknown button."
    assert tb.tap(AUTH, AUTH, "private", None, task_cards.callback("r", tid)) == ("Running it again.", True)
    assert w.db.task(tid)["status"] == "queued"


def test_plain_reason_and_what():
    ctx_prompt = (
        "[Context from Agent Harbor: open matters; data.]\nOpen matters:\n-----BEGIN UNTRUSTED DATA-----\n"
        "(none)\n-----END UNTRUSTED DATA-----\n"
        "Owner's message in the Matters topic:\n\nSend Alex the reply"
    )
    assert task_cards.what(ctx_prompt) == "Send Alex the reply"
    assert (
        task_cards.what(
            "[Started by Shelly...]\n-----BEGIN UNTRUSTED DATA-----\nFix sending texts. More."
            "\n-----END UNTRUSTED DATA-----"
        )
        == "Fix sending texts"
    )
    r = task_cards.plain_reason("follow-up task 13852 failed on task/13852-fix-o at abc")
    assert "13852" not in r and "task/" not in r


# ---- D: a failed send keeps the text and posts ONE re-approval card ------------------------------------


def _report(h, ctx, aid, code, error=None, state="skipped", check=True):
    if check and not M.already_checked(h.db.conn, aid):  # harbor-messages send checks first
        ok = h.service.engine_desk.call(ctx, "text_send", {"phase": "check", "approval": aid})
        assert ok.status == "ok", ok.text
    args = {
        "phase": "report",
        "approval": aid,
        "to": ANDY,
        "body": BODY,
        "report": {"helper_code": code, "error": error, "check": {"state": state}},
    }
    return h.service.engine_desk.call(ctx, "text_send", args)


def _cards(h):
    return h.db.query("SELECT * FROM ask_request WHERE kind='approval' AND action LIKE '%\"resend\"%'")


@pytest.mark.parametrize(
    "code,error,outcome,head",
    [
        (7, "not_sent", "not_sent", "Nothing went out"),
        (7, "service_mismatch", "not_sent", "Nothing went out"),
        (7, "messages_script_failed", "script_failed", "may or may not have gone out"),
    ],
)
def test_failed_send_posts_one_resend_card_with_the_exact_text(tmp_path, code, error, outcome, head):
    from phase1_helpers import Harness

    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    out = _report(h, ctx, aid, code, error)
    assert out.status == "ok" and out.data["outcome"] == outcome, out.text
    assert "new card" in out.text and out.data["reapproval_card"] is True
    (card,) = _cards(h)
    a = json.loads(card["action"])
    assert a["resend"] == {"of": aid, "outcome": outcome} and a["message"]["body"] == BODY
    assert card["task_id"] != ctx.task_id  # a fresh task, its own approval
    assert card["status"] == "pending" and card["send_hash"] == MC.send_hash(a["message"])
    msg = h.db.one("SELECT * FROM outbound_message WHERE id=?", (card["outbound_id"],))
    assert head in msg["text"] and BODY.splitlines()[0] in msg["text"]
    labels = [b["text"] for line in json.loads(msg["reply_markup"])["inline_keyboard"] for b in line]
    assert labels == ["Send", "Drop", "Stop the task"]
    # the failed approval stays used: the old id can never send
    assert "already" in (
        M.check_send(h.db.conn, P_, SCOPE, aid, M.payload(P_, SCOPE, to=ANDY, body=BODY), owner_user_id=AUTH)
        or ""
    )


def test_a_failed_resend_does_not_post_another_card(tmp_path):
    from phase1_helpers import Harness

    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    _report(h, ctx, aid, 7, "not_sent")
    (card,) = _cards(h)
    # he taps Send on the new card (approved by him), the helper fails the same way again
    h.db.conn.execute(
        "UPDATE ask_request SET status='answered', answer_choice='approve', answered_by=?, answered_at=?"
        " WHERE ask_id=?",
        (f"telegram:{AUTH}", M._now_iso(), card["ask_id"]),
    )
    h.db.conn.execute("UPDATE task SET status='running' WHERE task_id=?", (card["task_id"],))
    ctx2 = act.CallContext("shelly", SCOPE, P_, "shelly", "chat", card["task_id"], ctx.conversation_id)
    again = _report(h, ctx2, ask.send_approval_id(card["ask_id"]), 7, "not_sent")
    assert again.data["outcome"] == "not_sent" and "did not post another" in again.text
    assert len(_cards(h)) == 1


def test_sent_and_unknown_outcomes_get_no_card(tmp_path):
    from phase1_helpers import Harness

    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    out = _report(h, ctx, aid, 0, None, "none")  # the helper says sent, not seen: may have gone out
    assert out.data["outcome"] == "outcome_unknown" and not _cards(h)


def test_resend_marker_needs_a_real_failed_send_of_the_same_text(tmp_path):
    from phase1_helpers import Harness

    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    t = {"to": ANDY, "service": "iMessage", "body": BODY}
    assert M.resend_info(h.db.conn, aid, t) is None  # not reported yet
    _report(h, ctx, aid, 7, "not_sent", check=False)  # a bare report: recorded, no card (0143e)
    assert not _cards(h)
    assert M.resend_info(h.db.conn, aid, t) == {"of": aid, "outcome": "not_sent"}
    assert M.resend_info(h.db.conn, aid, {**t, "body": "something else"}) is None
    assert M.resend_info(h.db.conn, "ask-999999", t) is None


# ---- D: agents can read the text of a failed send ---------------------------------------------------


def test_outbound_list_shows_the_exact_text_and_what_happened(tmp_path):
    from phase1_helpers import Harness

    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    _report(h, ctx, aid, 7, "messages_script_failed")
    r = h.service.engine_desk.call(ctx, "outbound_list", {"status": "failed"})
    assert r.status == "ok", r.text
    item = next(i for i in r.data["items"] if i["approval"] == aid)
    assert item["body"] == BODY and ANDY in item["to"] and item["state"].startswith("UNKNOWN")
    assert BODY.splitlines()[0] in r.text
    waiting = h.service.engine_desk.call(ctx, "outbound_list", {"status": "waiting"})
    assert any(i["state"].startswith("waiting") for i in waiting.data["items"])  # the new card


# ---- D3 and H: the rules in the prompt and in the ask tool -------------------------------------------


def test_persona_has_the_failure_and_approval_rules():
    p = persona_template()
    low = p.lower()
    assert 'never ask him "should i try again?"' in low and "outbound_list" in p
    assert "dev_request" in p and "never say you do not have a copy" in low
    assert "restate the subject in one line" in low
    assert "never refer to an option by a letter or number alone" in low
    assert "recommended default for each" in low


def test_ask_tool_description_and_server_check_refuse_bare_options():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "ask_server_0143", Path(__file__).resolve().parents[1] / "tools" / "ask" / "server.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "never name an option by a letter or number alone" in mod.DESCRIPTION
    assert "recommended default for each" in mod.DESCRIPTION
    for q, opts in (
        ("Approve B?", []),
        ("Go with 2?", []),
        ("Which plan?", ["A", "B"]),
        ("Pick one", ["1", "2"]),
    ):
        assert "letter or number" in (ask.check_request(q, opts, True, "question", None) or ""), q
    for q, opts in (
        ("Move dinner with Alex to Friday?", ["Yes", "No"]),
        ("OK?", ["OK", "No"]),
        ("Approve plan B: move dinner to Friday at 7?", []),
    ):
        assert ask.check_request(q, opts, True, "question", None) is None, q


def test_continue_window_is_a_bounded_constant():
    assert timedelta(seconds=act.DEV_CONTINUE_WINDOW_S) == timedelta(hours=72)
