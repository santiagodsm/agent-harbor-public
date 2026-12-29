"""Task 0143f: review fixes on 0143b (no caps on agent work).

- the plain-text fallback honours Telegram's 429 exactly like the main path (wait, release the rest
  of the batch) and resumes at the first undelivered chunk: nothing delivered is ever resent;
- the fallback's success path does the same cleanup as the normal one; an Ask card that lost its
  buttons gets one line on how to answer;
- chat children: a spawn that bounces the same request back up the spawned_by chain is refused
  (loop detection, no depth or count cap);
- ledger.record_call needs an explicit cost_kind.
"""

from __future__ import annotations

import pytest
from phase1_helpers import AUTH, Harness
from telegram.error import BadRequest, RetryAfter

from agent_harbor.gateway.telegram_gateway import MAX_SEND_ATTEMPTS

NOTE = "sent as plain text"


class _Bot:
    """Wraps the harness FakeBot's _post: every formatted sendMessage (parse mode or buttons) is
    refused with a 400; the plain sends listed in `flood_at` (1-based count of plain sends) raise a
    429 instead of going out."""

    def __init__(self, bot, flood_at=()):
        self.bot, self.orig, self.flood_at, self.plain = bot, bot._post, set(flood_at), 0

    async def __call__(self, endpoint, data=None, **kw):
        if endpoint == "sendMessage":
            d = data or {}
            if d.get("reply_markup") or d.get("parse_mode"):
                raise BadRequest("Button_data_invalid")
            self.plain += 1
            if self.plain in self.flood_at:
                raise RetryAfter(3)
        return await self.orig(endpoint, data, **kw)


def _patch(bot, flaky):
    with bot._unfrozen():
        bot._post = flaky


def _row(h, needle: str):
    return [r for r in h.db.outbound() if needle in r["text"]][-1]


async def test_429_during_the_plain_fallback_waits_and_never_resends_a_delivered_chunk(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    _patch(h.bot, _Bot(h.bot, flood_at={2}))
    long_text = "\n".join(f"LINE{i:04d} " + "x" * 60 for i in range(200))  # ~14 KB: several chunks
    h.service.reply(AUTH, None, long_text)
    h.service.reply(AUTH, None, "SECOND ROW")
    for _ in range(MAX_SEND_ATTEMPTS):
        await h.gw.flush_outbox()
    first = _row(h, "LINE0000")
    # the fallback sent chunk 1, then Telegram said 429 on chunk 2: the row waits, nothing dropped
    assert first["status"] == "pending" and first["chunks_sent"] == 1
    assert h.gw._send_not_before > 0
    # the rest of the batch went back unattempted (no attempt counted) and waits too
    second = _row(h, "SECOND ROW")
    assert second["status"] == "pending" and second["attempts"] == MAX_SEND_ATTEMPTS - 1
    assert await h.gw.flush_outbox() == 0  # still inside the wait: nothing is sent
    h.gw._send_not_before = 0.0  # the wait is over
    await h.gw.flush_outbox()
    assert _row(h, "LINE0000")["status"] == "sent" and _row(h, "SECOND ROW")["status"] == "sent"
    sent = [m["text"] for m in h.bot.sent()]
    body = "\n".join(t for t in sent if "LINE" in t)
    for i in range(200):  # every line went out exactly once
        assert body.count(f"LINE{i:04d} ") == 1, i
    assert sum(NOTE in t for t in sent if "LINE" in t) == 1  # the note is not repeated on resume
    assert not any(m.get("parse_mode") or m.get("reply_markup") for m in h.bot.sent() if "LINE" in m["text"])


async def test_fallback_success_does_the_normal_cleanup(tmp_path, monkeypatch):
    from agent_harbor.gateway.telegram_gateway import TEXT_CARD_CANCELLED

    h = Harness(tmp_path)
    await h.start()
    _patch(h.bot, _Bot(h.bot))
    finished, stripped, typing = [], [], []
    monkeypatch.setattr(h.gw.drafts, "finish", lambda tid: _rec(finished, tid))
    monkeypatch.setattr(h.gw.asks, "strip_cancelled", lambda tid: _rec(stripped, tid))
    monkeypatch.setattr(h.gw, "stop_typing", lambda tid: typing.append(tid))
    h.db.enqueue_outbound(AUTH, None, "the agent answer", task_id=41, kind="agent:mini-worker")
    h.db.enqueue_outbound(AUTH, None, "Text card cancelled.", task_id=42, kind=TEXT_CARD_CANCELLED)
    for _ in range(MAX_SEND_ATTEMPTS):
        await h.gw.flush_outbox()
    assert _row(h, "the agent answer")["status"] == "sent"
    assert finished == [41] and typing == [41] and stripped == [42]


async def _rec(seen: list, tid):
    seen.append(tid)


async def _ask_card_falls_back(tmp_path, body: dict):
    """A parked question whose card Telegram refuses (bad buttons), resent as plain text."""
    from test_ask_tool import parked_task

    h = Harness(tmp_path)
    tid, _c, thread = await parked_task(h, body)
    with h.db.tx() as c:  # as if the card had been refused four times
        c.execute(
            "UPDATE outbound_message SET status='pending', chunks_sent=0, attempts=?,"
            " telegram_message_id=NULL"
            " WHERE kind='ask'",
            (MAX_SEND_ATTEMPTS - 1,),
        )
    _patch(h.bot, _Bot(h.bot))
    await h.gw.flush_outbox()
    assert h.db.one("SELECT status FROM outbound_message WHERE kind='ask'")["status"] == "sent"
    return h, tid, thread, h.bot.sent()[-1]


async def test_ask_card_without_buttons_says_how_to_answer_in_words(tmp_path):
    from test_ask_tool import ASK, message, the_ask

    h, tid, thread, last = await _ask_card_falls_back(tmp_path, ASK)
    assert "Which date" in last["text"] and not last.get("reply_markup")
    assert "The buttons could not be shown. This question takes a written answer" in last["text"]
    assert "topic" in last["text"]
    # and that really works: a plain message in the topic answers the only pending question
    await h.gw.handle_update(message(h, "Tuesday", thread))
    assert the_ask(h)["status"] == "answered" and h.db.task(tid)["status"] == "queued"


async def test_tap_only_ask_card_without_buttons_says_it_cannot_be_answered_here(tmp_path):
    from test_ask_tool import ASK

    _h, _tid, _thread, last = await _ask_card_falls_back(tmp_path, dict(ASK, allow_free_text=False))
    assert "needs a tap, so it cannot be answered here" in last["text"]


# ---- ledger: cost_kind is explicit --------------------------------------------------------------


def test_record_call_requires_an_explicit_cost_kind(tmp_path):
    import inspect

    from agent_harbor.usage import ledger as L

    p = inspect.signature(L.record_call).parameters["cost_kind"]
    assert p.default is inspect.Parameter.empty and p.kind is inspect.Parameter.KEYWORD_ONLY


def test_no_record_call_without_cost_kind_in_src():
    """Every caller names its cost kind, so subscription work can never count as real API money."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src"
    missing = []
    for f in src.rglob("*.py"):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                # `**fields` (fast_api._record) carries it in the dict; checked by its own tests
                if name == "record_call" and not any(k.arg in ("cost_kind", None) for k in node.keywords):
                    missing.append(f"{f.name}:{node.lineno}")
    assert missing == []


# ---- chat children: loop detection, not a depth or count cap -------------------------------------


async def test_spawn_refuses_a_request_bouncing_down_the_chain_but_not_depth(tmp_path):
    from phase1_helpers import MINI_TOKEN

    from agent_harbor.coordinator.collab import InvalidChildren

    h = Harness(tmp_path)
    threads = await h.start()
    h.register(MINI_TOKEN)
    await h.send("plan my week", thread_id=threads["mac_mini"])
    root = h.db.one("SELECT task_id, prompt FROM task ORDER BY task_id LIMIT 1")
    co = h.service.collab
    a, b = co.spawn(
        root["task_id"],
        [{"key": "a", "prompt": "check the calendar"}, {"key": "b", "prompt": "check the weather"}],
    )
    # the same request bounced back down (case and spaces do not make it new)
    with pytest.raises(InvalidChildren, match="loop"):
        co.spawn(a, [{"key": "x", "prompt": "Check  the CALENDAR"}])
    with pytest.raises(InvalidChildren, match="loop"):
        co.spawn(a, [{"key": "x", "prompt": root["prompt"]}])
    # the sibling's task for the same worker, started again by a descendant
    with pytest.raises(InvalidChildren, match="loop"):
        co.spawn(a, [{"key": "y", "prompt": "check the weather"}])
    # new work goes as deep and as wide as it needs: no depth or count cap
    parent = a
    for depth in range(8):
        kids = [{"key": f"k{i}", "prompt": f"level {depth} part {i}"} for i in range(12)]
        parent = co.spawn(parent, kids)[0]
    # the same parent repeating its own spawn is the idempotent retry, not a loop
    assert co.spawn(root["task_id"], [{"key": "a", "prompt": "check the calendar"}]) == [a]
    assert b


async def test_plan_fallback_child_may_carry_the_plan_request_but_not_bounce_it(tmp_path):
    from agent_harbor.coordinator.collab import InvalidChildren

    h = Harness(tmp_path)
    await h.start()
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"]
    plan = h.db.create_task(conv, "compare the two offers", None, kind="plan")
    (child,) = h.service.collab.spawn(plan, [{"key": "all", "prompt": "compare the two offers"}])
    with pytest.raises(InvalidChildren, match="loop"):
        h.service.collab.spawn(child, [{"key": "again", "prompt": "compare the two offers"}])
