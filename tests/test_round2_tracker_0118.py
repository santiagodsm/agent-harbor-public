"""Round 2 integration (task 0118 item b, review r2 should-fix 1 and 2): his answer on an approval
card (engine action, chat email, contact change, text, engine email path) moves the Family Action
Tracker items named on that card, in the shared AskDesk.answer path, with the approval's real id.

Review r2: only items named on the card count. Code checks and records them at park time
(action.tracker), the card shows their titles, and the titles are inside the question's payload
hash. The task link alone, or approval refs a model wrote, never move an item. Items live in the
real scope `personal:owner` while chat cards carry `personal`: both sides are normalized.
"""

from __future__ import annotations

import json

import pytest
import test_chat_contacts_write as CW
import test_chat_mail_send as CM
from phase1_helpers import AUTH
from test_ask_tool import ASK, parked_task, the_ask
from test_messages_send_m4 import now_harness, text_ask
from test_round2_0118 import _on  # noqa: F401 - the switches fixture (autouse)

from agent_harbor import action_tracker as AT
from agent_harbor import ask

P_, REAL = "owner", "personal:owner"


def _item(
    h,
    title: str = "Pay camp USD 300",
    *,
    task_id: int | None = None,
    scope: str = REAL,
    status: str = "waiting_for_approval",
) -> int:
    person = scope.split(":", 1)[1] if ":" in scope else "owner"
    r = AT.link_source(
        h.db,
        person,
        scope,
        source_kind="task",
        source_id=task_id if task_id is not None else 900_000,
        title=title,
        requester=person,
        item_owner=person,
        created_by="shelly",
        status=status,
    )
    assert r.ok, r.text
    return int(r.data["item_id"])


def _status(h, item_id: int):
    return h.db.one("SELECT status, approval_refs FROM action_item WHERE item_id=?", (item_id,))


GENERIC = {
    **ASK,
    "kind": "approval",
    "options": [],
    "allow_free_text": False,
    "action": {"tool": "Bash", "text": "rm -rf build", "summary": "clean the build"},
}

CARDS = {
    "generic": lambda: GENERIC,
    "mail": lambda: CM.ask_body(),
    "contact": lambda: CW.ask_body(CW.UPDATE),
    "text": lambda: text_ask(),
}


def _named(body: dict, *ids: int) -> dict:
    return {**body, "tracker_items": list(ids)}


@pytest.mark.parametrize("card", sorted(CARDS))
@pytest.mark.parametrize("code", ["a", "r"])
async def test_approval_card_moves_the_item_named_on_it(tmp_path, card, code):
    h = now_harness(tmp_path)
    item = _item(h)  # personal:owner; the card's scope is the chat lease's 'personal'
    await parked_task(h, _named(CARDS[card](), item))
    a = the_ask(h)
    assert a["kind"] == "approval" and a["scope"] == "personal", card
    action = json.loads(a["action"])
    assert action["tracker"] == [{"id": item, "title": "Pay camp USD 300"}]
    assert "Pay camp USD 300" in h.bot.sent()[-1]["text"]  # he sees which item his answer moves
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], code, a["payload_hash"][:12])
    assert ok
    st = _status(h, item)
    assert st["status"] == ("running" if code == "a" else "rejected"), card  # approved is never complete
    assert ask.send_approval_id(a["ask_id"]) in st["approval_refs"]


async def test_an_item_on_the_same_task_but_not_named_never_moves(tmp_path):
    """Review r2 should-fix 2, failure 1: 'pay camp' waits in a chat task that then posts a
    contact card; approving the contact must not move the camp item."""
    h = now_harness(tmp_path)
    tid, _, _ = await parked_task(h, CW.ask_body(CW.UPDATE))
    camp = _item(h, task_id=tid)  # linked to the very same task
    a = the_ask(h)
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert ok and _status(h, camp)["status"] == "waiting_for_approval"


async def test_approval_refs_a_model_wrote_never_aim_a_card(tmp_path):
    """Review r2 should-fix 2, failure 2: action_update approval_ref="ask-<n>" is not his OK."""
    h = now_harness(tmp_path)
    item = _item(h)
    with h.db.tx() as c:  # as action_update approval_ref would leave it
        c.execute("UPDATE action_item SET approval_refs=? WHERE item_id=?", (json.dumps(["ask-1"]), item))
    await parked_task(h, GENERIC)
    a = the_ask(h)
    assert a["ask_id"] == 1
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert ok and _status(h, item)["status"] == "waiting_for_approval"


@pytest.mark.parametrize("why", ["not waiting", "other scope", "unknown"])
async def test_a_card_naming_an_item_it_cannot_move_is_refused(tmp_path, why):
    h = now_harness(tmp_path)
    if why == "not waiting":
        item = _item(h, status="running")
    elif why == "other scope":
        item = _item(h, scope="personal:andy")
    else:
        item = 4242
    await parked_task(h, _named(GENERIC, item))
    assert h.db.one("SELECT COUNT(*) FROM ask_request")[0] == 0  # never parked
    assert any("refused" in m["text"] for m in h.bot.sent())


async def test_the_titles_are_in_the_payload_hash(tmp_path):
    h = now_harness(tmp_path)
    item = _item(h)
    await parked_task(h, _named(GENERIC, item))
    a = the_ask(h)
    action = json.loads(a["action"])
    swapped = {**action, "tracker": [{"id": item, "title": "Something else"}]}
    assert ask.payload_hash(a["task_id"], a["kind"], a["question"], [], False, swapped) != a["payload_hash"]
    with h.db.tx() as c:  # a changed record no longer matches the card he saw
        c.execute("UPDATE ask_request SET action=? WHERE ask_id=?", (ask._canon(swapped), a["ask_id"]))
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert not ok and _status(h, item)["status"] == "waiting_for_approval"


async def test_engine_email_card_uses_the_engine_approval_id(tmp_path):
    h = now_harness(tmp_path)
    item = _item(h)
    tid, _, _ = await parked_task(h, _named(GENERIC, item))
    a = the_ask(h)
    now = h.db.now()
    cur = h.db.conn.execute(
        "INSERT INTO engine_action (caller, scope, owner, origin, type, payload, payload_hash,"
        " idempotency_key, decision, state, created_at, updated_at)"
        " VALUES ('shelly', ?, 'owner', 'job', 'send_reply', '{}', 'h', 'k-e', 'ask', 'proposed', ?, ?)",
        (a["scope"], now, now),
    )
    h.db.conn.execute(
        "INSERT INTO engine_approval (approval_id, caller, scope, owner, action, payload_hash, action_id,"
        " task_id, ask_id, expires_at, created_at)"
        " VALUES (?, 'shelly', ?, 'owner', 'mail.send', 'h', ?, ?, ?, 0, ?)",
        ("e" * 32, a["scope"], cur.lastrowid, tid, a["ask_id"], now),
    )
    h.db.conn.commit()
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert ok and "e" * 32 in _status(h, item)["approval_refs"]


async def test_mail_change_request_keeps_the_item_waiting_and_questions_move_nothing(tmp_path):
    h = now_harness(tmp_path)
    item = _item(h)
    await parked_task(h, _named(CM.ask_body(), item))
    a = the_ask(h)
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], None, None, text="say Tuesday")
    assert ok and _status(h, item)["status"] == "waiting_for_approval"
    # a question card cannot name items at all
    h2 = now_harness(tmp_path / "q")
    other = _item(h2)
    await parked_task(h2, _named(ASK, other))
    assert h2.db.one("SELECT COUNT(*) FROM ask_request")[0] == 0
    assert _status(h2, other)["status"] == "waiting_for_approval"


async def test_edit_on_a_text_card_keeps_the_named_items(tmp_path):
    h = now_harness(tmp_path)
    item = _item(h)
    await parked_task(h, _named(text_ask(), item))
    a = the_ask(h)
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", a["ask_id"], None, None, text="Llego en 10")
    assert ok
    b = the_ask(h)
    assert b["ask_id"] != a["ask_id"] and json.loads(b["action"])["tracker"][0]["id"] == item
    _, ok = h.service.asks.answer(AUTH, AUTH, "private", b["ask_id"], "a", b["payload_hash"][:12])
    assert ok and _status(h, item)["status"] == "running"
