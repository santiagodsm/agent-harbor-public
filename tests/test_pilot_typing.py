"""2026-10-27: the coordinator speaks as Pilot 🐬, and the typing indicator is repeated while a
user's message is being handled (stops on the reply, on failure/cancel, at the cap, on stop)."""

from __future__ import annotations

import asyncio

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness
from telegram.error import BadRequest, RetryAfter

from agent_harbor import agents
from agent_harbor.agents import pilot_says
from agent_harbor.gateway.telegram_gateway import TelegramGateway

# ---- Pilot identity -----------------------------------------------------------------------------


def test_pilot_identity_comes_from_registry(tmp_path):
    assert agents.COORDINATOR.name == "Pilot" and agents.COORDINATOR.emoji == "🐬"
    assert pilot_says("hi") == "🐬 Pilot: hi"
    assert pilot_says("done", 7) == "🐬 Pilot (task 0007): done"
    assert "coordinator" not in agents.AGENTS and "pilot" not in agents._aliases()  # never a routing target
    other = tmp_path / "agents.json"
    other.write_text('{"coordinator": {"name": "Nav", "emoji": "N"}, "agents": []}')
    assert agents.load_coordinator(other).display == "N Nav"
    missing = tmp_path / "missing.json"
    missing.write_text('{"agents": []}')
    with pytest.raises(ValueError):
        agents.load_coordinator(missing)


async def test_coordinator_messages_are_signed_by_pilot(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    aa = topics["all_agents"]
    for cmd in (
        "/help",
        "/tasks",
        "/topics",
        "/history x",
        "/cancel 99",
        "/usage 0",
        "/project nope",
        "/stop",
    ):
        await h.send(cmd, thread_id=aa)
    await h.send("is my MacBook backed up?", thread_id=aa)  # MacBook offline: queued note
    h.service.alert(AUTH, "something broke", 1)
    await h.gw.flush_outbox()
    texts = [d["text"] for d in h.bot.sent()]
    assert texts and all(t.startswith("🐬 Pilot") for t in texts), texts
    assert not any("[Coordinator" in t for t in texts)
    assert any(t.startswith("🐬 Pilot: Write in a topic") for t in texts)  # /help
    assert any("Unknown command /history" in t for t in texts)  # dropped in task 0021
    assert any(t.startswith("🐬 Pilot (task 0001): something broke") for t in texts)  # alert shows the number


# ---- continuous typing indicator ----------------------------------------------------------------


def actions(h) -> list[dict]:
    return [d for e, d in h.bot.calls if e == "sendChatAction"]


async def setup_running(tmp_path, interval=0.01, cap=5.0):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    h.gw.typing_interval_s, h.gw.typing_cap_s = interval, cap
    await h.send("hello", thread_id=topics["mac_mini"])
    return h, topics, mini


async def wait_until(pred, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < end, "condition not reached"
        await asyncio.sleep(0.01)


async def test_typing_repeats_in_the_topic_and_stops_on_reply(tmp_path):
    h, topics, mini = await setup_running(tmp_path)
    await wait_until(lambda: len(actions(h)) >= 4)
    assert {(a["chat_id"], a["action"], a.get("message_thread_id")) for a in actions(h)} == {
        (AUTH, "typing", topics["mac_mini"]),
        (AUTH, "typing", None),  # chat-level fallback (test_typing_also_sent_chat_level_in_a_topic)
    }
    lease = mini.post("/v1/lease/next").json()["task"]
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": "hi"},
    )
    assert r.status_code == 200, r.text
    await h.gw.flush_outbox()
    assert h.bot.sent()[-1]["text"] == "🐢 Shelly: hi"
    assert h.gw._typing_loops == {}
    n = len(actions(h))
    await asyncio.sleep(0.05)
    assert len(actions(h)) == n  # nothing after the reply


async def test_typing_stops_on_worker_failure(tmp_path):
    h, _, mini = await setup_running(tmp_path)
    lease = mini.post("/v1/lease/next").json()["task"]
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "failed", "error": "boom"},
    )
    assert r.status_code == 200, r.text
    await h.gw.flush_outbox()
    assert any("I could not finish this" in d["text"] and "boom" in d["text"] for d in h.bot.sent())
    assert h.gw._typing_loops == {}


async def test_typing_stops_on_cancel(tmp_path):
    h, topics, _ = await setup_running(tmp_path)
    assert 1 in h.gw._typing_place
    await h.send("/cancel 1", thread_id=topics["mac_mini"])  # the flush after it reaps the loop
    assert h.db.task(1)["status"] == "cancelled"
    assert h.gw._typing_loops == {}


async def test_typing_stops_at_cap(tmp_path):
    h, _, _ = await setup_running(tmp_path, interval=0.01, cap=0.05)
    loop = h.gw._typing_loops[h.gw._typing_place[1]]
    await asyncio.wait_for(loop, 1.0)  # ends by itself
    await asyncio.sleep(0)  # done callback
    assert h.gw._typing_loops == {} and h.gw._typing_place == {}
    n = len(actions(h))
    assert 4 <= n <= 16  # 2..8 beats, two calls per beat in a topic (chat-level fallback)
    await asyncio.sleep(0.05)
    assert len(actions(h)) == n


async def test_stop_all_typing_leaves_no_task(tmp_path):
    h, topics, _ = await setup_running(tmp_path)
    await h.send("again", thread_id=topics["mac_mini"])
    loops = list(h.gw._typing_loops.values())
    assert len(loops) == 1 and h.gw._typing_tasks == {(AUTH, topics["mac_mini"]): {1, 2}}  # one per topic
    await h.gw.stop_all_typing()
    assert h.gw._typing_loops == {} and all(t.done() for t in loops)
    stop = asyncio.Event()
    stop.set()
    await h.send("third", thread_id=topics["mac_mini"])
    await h.gw.outbox_loop(stop)  # the outbox loop ending (coordinator stop) cancels them too
    assert h.gw._typing_loops == {}


def bare_gateway() -> TelegramGateway:
    gw = TelegramGateway.__new__(TelegramGateway)
    gw._init_typing_state()
    gw._flush_lock = asyncio.Lock()
    return gw


class FlakyBot:
    """send_chat_action: 429 first, then a BadRequest, then fine."""

    def __init__(self):
        self.n = 0

    async def send_chat_action(self, **kw):
        self.n += 1
        if self.n == 1:
            raise RetryAfter(0)
        if self.n == 2:
            raise BadRequest("thread not found")
        return True


async def test_typing_loop_ignores_telegram_errors_and_backs_off():
    gw = bare_gateway()
    gw.bot = FlakyBot()
    await asyncio.wait_for(gw._typing_loop(AUTH, 7, 0.01, 0.2), 2.0)  # never raises, ends at the cap
    assert gw.bot.n >= 3


async def test_typing_loop_waits_out_a_429():
    class LimitedBot:
        n = 0

        async def send_chat_action(self, **kw):
            self.n += 1
            raise RetryAfter(1)

    gw = bare_gateway()
    gw.bot = LimitedBot()
    await asyncio.wait_for(gw._typing_loop(AUTH, 7, 0.01, 0.2), 2.0)
    assert gw.bot.n == 1  # backed off past the cap instead of retrying every 10 ms


# ---- review fixes 2026-10-27: one loop per chat/topic, typing never delays replies ---------------


def complete(mini, result: str) -> None:
    lease = mini.post("/v1/lease/next").json()["task"]
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": result},
    )
    assert r.status_code == 200, r.text


async def test_one_typing_loop_per_topic_until_the_last_reply(tmp_path):
    h, topics, mini = await setup_running(tmp_path)
    await h.send("second question", thread_id=topics["mac_mini"])
    place = (AUTH, topics["mac_mini"])
    assert list(h.gw._typing_loops) == [place] and h.gw._typing_tasks[place] == {1, 2}
    complete(mini, "first answer")
    await h.gw.flush_outbox()
    assert h.gw._typing_tasks[place] == {2} and not h.gw._typing_loops[place].done()  # still typing
    n = len(actions(h))
    await wait_until(lambda: len(actions(h)) > n)
    complete(mini, "second answer")
    await h.gw.flush_outbox()
    assert h.gw._typing_loops == {} and h.gw._typing_place == {} and h.gw._typing_tasks == {}
    n = len(actions(h))
    await asyncio.sleep(0.05)
    assert len(actions(h)) == n


async def test_typing_is_quiet_while_the_outbox_sends(tmp_path):
    h, _, _ = await setup_running(tmp_path)
    await h.gw._flush_lock.acquire()  # a flush is sending a real reply
    try:
        await asyncio.sleep(0.02)
        n = len(actions(h))
        await asyncio.sleep(0.05)
        assert len(actions(h)) == n
    finally:
        h.gw._flush_lock.release()
    await wait_until(lambda: len(actions(h)) > n)


async def test_send_429_does_not_hold_the_outbox_lock_and_silences_typing(tmp_path):
    h, topics, _ = await setup_running(tmp_path)
    real = h.bot._post

    async def limited(endpoint, data=None, **kw):
        if endpoint == "sendMessage":
            h.bot.calls.append((endpoint, dict(data or {})))
            raise RetryAfter(30)
        return await real(endpoint, data, **kw)

    with h.bot._unfrozen():
        h.bot._post = limited
    h.service.alert(AUTH, "something broke", 1)
    clock = asyncio.get_running_loop()
    t0 = clock.time()
    await asyncio.wait_for(h.gw.flush_outbox(), 1.0)  # returns at once instead of sleeping 30 s
    assert clock.time() - t0 < 1.0 and not h.gw._flush_lock.locked()
    assert h.gw._send_not_before > clock.time() + 20 and h.gw._typing_quiet_until > clock.time() + 20
    tries = len([c for c in h.bot.calls if c[0] == "sendMessage"])
    assert await h.gw.flush_outbox() == 0  # still inside the 429 window: nothing sent, no new try
    assert len([c for c in h.bot.calls if c[0] == "sendMessage"]) == tries
    n = len(actions(h))
    await asyncio.sleep(0.05)
    assert len(actions(h)) == n  # typing stays quiet during the window
    assert h.db.one("SELECT status FROM outbound_message WHERE text LIKE '%something broke%'")[0] == "pending"
    await h.gw.stop_all_typing()


# ---- 2026-10-27 typing indicator fix (task 0020) --------------------------------------------------
# The owner never saw "typing…" in his bot topics although the gateway sent it: Telegram answers
# ok:true to a topic-scoped sendChatAction in a bot private chat with topics (even for a topic id
# that does not exist), and some clients do not show it. Failures were DEBUG only, so nothing in
# the coordinator log showed whether typing ran at all.


async def test_typing_also_sent_chat_level_in_a_topic(tmp_path):
    h, topics, _ = await setup_running(tmp_path, interval=1.0)  # one beat in the test window
    await wait_until(lambda: len(actions(h)) >= 2)
    first, second = actions(h)[:2]
    assert first["message_thread_id"] == topics["mac_mini"]
    assert second["chat_id"] == AUTH and second.get("message_thread_id") is None


async def test_no_duplicate_chat_level_action_outside_topics():
    class Bot:
        calls: list = []

        async def send_chat_action(self, **kw):
            self.calls.append(kw)
            return True

    gw = bare_gateway()
    gw.bot = Bot()
    await gw._send_typing(AUTH, None)
    assert gw.bot.calls == [{"chat_id": AUTH, "action": "typing", "message_thread_id": None}]


async def test_typing_failures_are_warnings_rate_limited_per_topic(caplog):
    class Rejecting:
        async def send_chat_action(self, **kw):
            raise BadRequest("message thread not found")

    gw = bare_gateway()
    gw.bot = Rejecting()
    with caplog.at_level("DEBUG", logger="agent_harbor.gateway"):
        await asyncio.wait_for(gw._typing_loop(AUTH, 7, 0.01, 0.1), 2.0)
        await asyncio.wait_for(gw._typing_loop(AUTH, 9, 0.01, 0.05), 2.0)
    warns = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warns) == 2  # one per chat/topic, not one per beat
    assert "topic 7" in warns[0].getMessage() and "message thread not found" in warns[0].getMessage()
    assert "topic 9" in warns[1].getMessage()


async def test_typing_start_accept_and_stop_are_logged(tmp_path, caplog):
    with caplog.at_level("INFO", logger="agent_harbor.gateway"):
        h, topics, mini = await setup_running(tmp_path)
        await wait_until(lambda: len(actions(h)) >= 2)
        complete(mini, "hi")
        await h.gw.flush_outbox()
    msgs = [r.getMessage() for r in caplog.records if r.name == "agent_harbor.gateway"]
    t = topics["mac_mini"]
    assert f"typing started: chat {AUTH} topic {t} (task 1)" in msgs
    assert f"typing accepted by Telegram: chat {AUTH} topic {t}" in msgs
    assert f"typing stopped: chat {AUTH} topic {t} (task 1 finished)" in msgs
