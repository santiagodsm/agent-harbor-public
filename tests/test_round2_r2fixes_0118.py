"""Review r2 fixes (task 0118, night round 2) for sending texts: should-fix 3 to 8 and the minors
on the text card ([No] on a reply card, [Edit] keeps his words). Tracker items (should-fix 1, 2)
are in test_round2_tracker_0118.py; school (calendar dedupe, [Undo calendar]) in test_school_s1b.py.

Offline: the Harness coordinator, fake ports for Contacts/helper, a chat.db fixture in tmp_path.
Items and handles sit in the real scope `personal:owner`; chat cards carry `personal`.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest
from phase1_helpers import AUTH, Harness
from test_ask_tool import parked_task, the_ask
from test_messages_m1 import ChatDB
from test_messages_send_m4 import (
    ANDY,
    ANDY2,
    BODY,
    P_,
    SCOPE,
    FakePorts,
    _on,  # noqa: F401 - the switches fixture (autouse)
    approved_text,
    cli,
    ctx_for,
    desk_engine,
    known_contact,
    now_harness,
    text_ask,
    view,
)
from test_round2_0118 import _chat_and_proposal

from agent_harbor import ask
from agent_harbor import harbor_mac as HM
from agent_harbor import messages as TX
from agent_harbor import messages_card as MC
from agent_harbor import messages_send as M
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import settings as S
from agent_harbor.awareness import switches as SW
from agent_harbor.connectors import messages_sent as MSENT
from agent_harbor.connectors import messages_store as MS

# ---- should-fix 3: texting off revokes approvals he already gave ---------------------------------------


async def test_turning_texting_off_burns_unused_approvals_and_cancels_pending_cards(tmp_path):
    h = now_harness(tmp_path)
    await parked_task(h, text_ask())  # a card still waiting for his tap
    pending = the_ask(h)
    ctx = ctx_for(h)  # after the lease above, so this task is never leased
    approved = approved_text(h, ctx)  # tapped Send, not used yet
    assert view(h, approved)["used_at"] is None
    with h.db.tx() as c:
        M.turn_send_off(c, P_, SCOPE, "wrong chat for ask-9")
    # harbor-mac reads only this view: a used approval is refused there too
    assert view(h, approved)["used_at"] is not None
    p = M.payload(P_, SCOPE, to=ANDY, body=BODY)
    assert "already used" in M.check_approval(h.db.conn, approved, p, AUTH)
    row = h.db.one("SELECT status, send_used_at FROM ask_request WHERE ask_id=?", (pending["ask_id"],))
    assert row["status"] == "cancelled" and row["send_used_at"] is not None
    assert h.db.task(pending["task_id"])["status"] == "cancelled"


def test_the_guard_tick_revokes_when_the_switch_or_the_setting_goes_off(tmp_path, _on, monkeypatch):  # noqa: F811
    assert any(hk.name == "messages_send_guard" and hk.switch is None for hk in HK.HOOKS)
    h = Harness(tmp_path / "h")
    aid = approved_text(h, ctx_for(h))
    M.guard_tick(h.service)  # everything on: nothing changes
    assert view(h, aid)["used_at"] is None
    states = json.loads(_on.read_text())
    _on.write_text(json.dumps({**states, "messages_send": False}))
    SW.set_path(_on)
    M.guard_tick(h.service)
    assert view(h, aid)["used_at"] is not None
    # access.messages.send off for the card's person (his own settings change): revoked too
    _on.write_text(json.dumps(states))
    SW.set_path(_on)
    aid2 = approved_text(h, ctx_for(h), body="otro")
    real = M._setting
    monkeypatch.setattr(  # as his own settings change leaves it
        M, "_setting", lambda c, p, sc, k: False if k == "access.messages.send" else real(c, p, sc, k)
    )
    S.invalidate()
    M.guard_tick(h.service)
    assert view(h, aid2)["used_at"] is not None


# ---- should-fix 4 and 5: "from your Contacts" only from M1's cache ----------------------------------


def test_triage_reply_card_to_a_cached_contact_shows_her_name_without_the_warning(tmp_path):
    h = now_harness(tmp_path)
    known_contact(h)
    _chat_and_proposal(h)
    TX.tick(h.service, datetime.now(UTC))
    a = the_ask(h)
    msg = json.loads(a["action"])["message"]
    assert msg["match"] == "contact" and msg["name"] == "Andy" and "warning" not in msg
    text = h.db.one("SELECT text FROM outbound_message WHERE id=?", (a["outbound_id"],))[0]
    assert "Andy" in text and "from your Contacts" in text and "Warning:" not in text


def test_a_contact_claim_for_a_number_the_cache_never_saw_is_typed_with_the_warning(tmp_path):
    h = Harness(tmp_path / "h")
    t, why = M.check_proposal(
        h.db.conn,
        P_,
        SCOPE,
        {"to": "+15125550177", "service": "iMessage", "body": "hola", "match": "contact", "name": "Andy"},
    )
    assert t is not None, why
    assert t["match"] == "typed" and t.get("warning") is True and "name" not in t
    # a cached contact shows the cache's name, never the one the session wrote
    known_contact(h, "+15125550177", "Tía Rosa")
    t, _ = M.check_proposal(
        h.db.conn,
        P_,
        SCOPE,
        {"to": "+15125550177", "service": "iMessage", "body": "hola", "match": "contact", "name": "Andy"},
    )
    assert t["match"] == "contact" and t["name"] == "Tía Rosa" and "warning" not in t


# ---- should-fix 6: the post-send check looks at every matching row ----------------------------------


@pytest.fixture
def chatdb(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    state = tmp_path / "state"
    db.msg(ANDY, "earlier")
    db.msg(ANDY2, "hola")
    db.conn.commit()
    assert MS.schema_check(db.path, state_dir=state).ok
    return db, state


def test_the_same_words_to_someone_else_right_after_do_not_make_a_wrong_chat(chatdb):
    db, state = chatdb
    since = time.time()
    kw = {"path": db.path, "state_dir": state, "wait_s": 0}
    db.msg(ANDY, "ok", from_me=1)  # Shelly's approved text to Andy
    db.msg(ANDY2, "ok", from_me=1)  # then he sends "ok" to someone else from his iPhone (newer)
    db.conn.commit()
    got = MSENT.find_sent(P_, SCOPE, to=ANDY, body="ok", since=since, **kw).data
    assert got["state"] == "right" and got["chat_guid"] == f"iMessage;-;{ANDY}"
    # only a match in another chat: still a wrong chat
    db.msg(ANDY2, "solo a otro", from_me=1)
    db.conn.commit()
    got = MSENT.find_sent(P_, SCOPE, to=ANDY, body="solo a otro", since=since, **kw).data
    assert got["state"] == "wrong" and got["handle"] == ANDY2


def test_a_wrong_only_match_waits_a_little_for_the_right_row(monkeypatch, chatdb):
    db, state = chatdb
    since = time.time()
    db.msg(ANDY2, "ya voy", from_me=1)  # his own copy to someone else lands first
    db.conn.commit()
    calls = {"n": 0}

    def sleep(_s):
        calls["n"] += 1
        if calls["n"] == 1:  # Shelly's row shows up on the next poll
            db.msg(ANDY, "ya voy", from_me=1)
            db.conn.commit()

    got = MSENT.find_sent(
        P_,
        SCOPE,
        to=ANDY,
        body="ya voy",
        since=since,
        path=db.path,
        state_dir=state,
        wait_s=30,
        poll_s=0,
        sleep=sleep,
    ).data
    assert got["state"] == "right" and calls["n"] == 1


# ---- should-fix 7: limits from the coordinator's own check rows; one check per approval ------------


def test_a_send_counts_even_when_the_session_skips_the_report_and_a_second_check_is_refused(tmp_path):
    h = now_harness(tmp_path)  # the limits count against the wall clock
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    args = {"phase": "check", "approval": aid}
    out = h.service.engine_desk.call(ctx, "text_send", args)
    assert out.status == "ok", out.text
    since = datetime.now(UTC).replace(microsecond=0)
    assert M.sends_since(h.db.conn, SCOPE, since.replace(hour=0, minute=0, second=0), ANDY) == 1  # no report
    again = h.service.engine_desk.call(ctx, "text_send", args)
    assert again.status != "ok" and "already used" in again.text
    # a report claiming the helper refused (helper_code 2) does not un-count it
    h.service.engine_desk.call(
        ctx,
        "text_send",
        {
            "phase": "report",
            "approval": aid,
            "to": ANDY,
            "body": BODY,
            "report": {"helper_code": 2, "error": "refused"},
        },
    )
    assert M.sends_since(h.db.conn, SCOPE, since.replace(hour=0, minute=0, second=0), ANDY) == 1
    # the counts hold whatever scope the session's ticket carries
    assert M.sends_since(h.db.conn, "personal", since.replace(hour=0, minute=0, second=0), ANDY) == 1


# ---- should-fix 8: [Send] passes the approval id only ------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "Dice \"hola\" y 'adiós' $HOME `ls` 👍🏽",
        "Línea uno\n\nLínea dos\n",
        "  espacios  ",
        "\\n no es salto",
    ],
)
def test_send_with_only_the_approval_id_sends_the_cards_exact_text(tmp_path, body):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx, body=body)
    ports = FakePorts(engine=desk_engine(h, ctx))
    code, out = cli(ports, "send", "--approval", aid)
    assert code == 0 and out["outcome"] == "sent", out
    ((cmd, params, approval),) = ports.helper_calls
    assert cmd == "send" and approval == aid and params == {"to": ANDY, "service": "iMessage", "body": body}
    assert (
        HM.payload_hash(HM.messages_payload(to=ANDY, service="iMessage", body=body))
        == view(h, aid)["payload_hash"]
    )
    assert ports.engine_calls[0] == {"phase": "check", "approval": aid}  # the session sent no text
    assert ports.engine_calls[1]["body"] == body  # the report is about exactly that text


def test_send_without_input_for_an_unknown_or_unapproved_card_is_refused(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    ports = FakePorts(engine=desk_engine(h, ctx))
    code, out = cli(ports, "send", "--approval", "ask-77")
    assert code == 4 and ports.helper_calls == []
    aid = approved_text(h, ctx)
    h.db.conn.execute("UPDATE ask_request SET answer_choice='reject' WHERE ask_id=?", (int(aid[4:]),))
    h.db.conn.commit()
    code, out = cli(ports, "send", "--approval", aid)
    assert code == 4 and "rejected" in out["message"] and ports.helper_calls == []


# ---- minors: [No] on a reply card, [Edit] keeps his words ---------------------------------------------


def test_no_on_a_reply_card_closes_the_task_without_a_session(tmp_path):
    h = now_harness(tmp_path)
    _chat_and_proposal(h)
    TX.tick(h.service, datetime.now(UTC))
    a = the_ask(h)
    assert MC.is_reply_task(h.db.task(a["task_id"]))
    assert TX.REPLY_TASK_PROMPT.startswith(MC.REPLY_TASK_PREFIX)
    note, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "r", a["payload_hash"][:12])
    assert ok and note == "Not sent."
    assert h.db.task(a["task_id"])["status"] == "completed"  # never queued: no model run
    assert h.db.one("SELECT answer_choice FROM ask_request WHERE ask_id=?", (a["ask_id"],))[0] == "reject"


async def test_no_on_a_chat_text_card_still_resumes_the_session(tmp_path):
    h = now_harness(tmp_path)
    tid, _, _ = await parked_task(h, text_ask())
    a = the_ask(h)
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "r", a["payload_hash"][:12])
    assert ok and h.db.task(tid)["status"] == "queued"


async def test_edit_keeps_his_exact_words_and_the_limit_is_on_his_raw_text(tmp_path):
    h = now_harness(tmp_path)
    await parked_task(h, text_ask())
    a = the_ask(h)
    words = "  Llego en 10,\nperdón 🙏  \n"
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], None, None, text=words)
    assert ok
    b = the_ask(h)
    assert json.loads(b["action"])["message"]["body"] == words
    assert b["send_hash"] == HM.messages_hash(to=ANDY, service="iMessage", body=words)
    # 1,001 characters of his own: refused, the card stands, never clipped to fit
    long = "x" * 1001
    note, ok = h.service.asks.answer(AUTH, AUTH, "private", b["ask_id"], None, None, text=long)
    assert not ok and "longer than 1000" in note
    assert the_ask(h)["ask_id"] == b["ask_id"] and the_ask(h)["status"] == "pending"
    assert ask.MAX_ANSWER > 1000  # the old clip (2,000) never hides the overflow
