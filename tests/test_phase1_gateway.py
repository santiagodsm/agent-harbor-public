"""Phase 1 Telegram gateway: authorization, dedupe, topics, threading, tags, commands."""

from __future__ import annotations

import json

from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, STRANGER, Harness, cb_update, msg_update


def audit(h, result):
    return h.db.query("SELECT * FROM audit_event WHERE result=?", (result,))


async def test_gateway_rejects_unknown_user_and_callbacks(tmp_path):
    h = Harness(tmp_path)
    assert await h.gw.handle_update(msg_update(h.bot, 1, "hello", user_id=STRANGER)) == "rejected"
    assert await h.gw.handle_update(msg_update(h.bot, 2, "/start", user_id=STRANGER)) == "rejected"
    assert await h.gw.handle_update(cb_update(h.bot, 3, user_id=STRANGER)) == "rejected"
    # the authorized user, but in a group chat, and a callback from a group: also rejected
    assert await h.gw.handle_update(msg_update(h.bot, 4, "hi", chat_type="group", chat_id=-100)) == "rejected"
    assert await h.gw.handle_update(cb_update(h.bot, 5, chat_type="group")) == "rejected"
    assert h.bot.calls == []  # nothing at all went to Telegram
    rows = audit(h, "rejected")
    assert len(rows) == 5
    assert {r["operation"] for r in rows} == {"telegram.message", "telegram.callback_query"}
    assert rows[0]["actor"] == f"telegram:{STRANGER}"
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 0
    assert h.db.query("SELECT COUNT(*) FROM conversation")[0][0] == 0


async def test_authorized_callback_is_answered(tmp_path):
    h = Harness(tmp_path)
    assert await h.gw.handle_update(cb_update(h.bot, 7)) == "processed"
    assert [e for e, _ in h.bot.calls] == ["answerCallbackQuery"]


async def test_update_dedupe(tmp_path):
    h = Harness(tmp_path)
    u = msg_update(h.bot, 77, "same message")
    assert await h.gw.handle_update(u) == "processed"
    assert await h.gw.handle_update(u) == "duplicate"
    h2 = h.reopen()  # also across a restart
    assert await h2.gw.handle_update(msg_update(h2.bot, 77, "same message")) == "duplicate"
    assert h2.db.query("SELECT COUNT(*) FROM task")[0][0] == 1
    assert len(h.bot.sent()) == 1 and h2.bot.sent() == []
    assert h2.db.next_update_offset() == 78


async def test_start_creates_topics_once(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    assert set(topics) == {"all_agents", "mac_mini", "macbook", "alerts"}
    created = [d["name"] for e, d in h.bot.calls if e == "createForumTopic"]
    assert created == ["All Agents", "Mac mini", "MacBook Pro", "Alerts & Approvals"]
    assert all(d["chat_id"] == AUTH for e, d in h.bot.calls if e == "createForumTopic")
    # each new topic gets an intro posted inside it
    intro_threads = {d["message_thread_id"] for d in h.bot.sent()}
    assert set(topics.values()) <= intro_threads
    await h.send("/start")
    assert len([e for e, _ in h.bot.calls if e == "createForumTopic"]) == 4


async def test_reply_carries_message_thread_id(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.bot.calls.clear()
    for key in ("mac_mini", "macbook", "all_agents"):
        await h.send("question", thread_id=topics[key])
        assert h.bot.sent()[-1]["message_thread_id"] == topics[key]
    for cmd in ("/status", "/help", "/topics", "/tasks", "/context"):
        await h.send(cmd, thread_id=topics["macbook"])
        assert h.bot.sent()[-1]["message_thread_id"] == topics["macbook"], cmd
    # outside any topic: no thread id is sent
    await h.send("/help")
    assert h.bot.sent()[-1]["message_thread_id"] is None


async def test_ack_tags_and_offline_queue_notice(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("hi macbook", thread_id=topics["macbook"])
    text = h.bot.sent()[-1]["text"]
    # queued note: no task number in the header (chat), but /cancel <n> so it can be dropped
    assert text.startswith("🐬 Pilot: 🐙 Inky (the MacBook Pro) is offline; queued")
    assert "/stop here drops it" in text and "/stop 1" not in text  # 0143: no task number
    h.register(MINI_TOKEN)
    n = len(h.bot.sent())
    await h.send("hi mini", thread_id=topics["mac_mini"])
    # no "working…" placeholder: nothing is sent until the answer, only a typing indicator
    assert len(h.bot.sent()) == n
    assert [d["action"] for e, d in h.bot.calls if e == "sendChatAction"] == ["typing"] * 2  # topic + chat


async def test_all_agents_routing_prefers_mini(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("anyone?", thread_id=topics["all_agents"])  # nobody online: any worker may take it
    assert h.db.task(1)["target_agent"] is None
    assert "no worker is online; queued" in h.bot.sent()[-1]["text"]
    h.register(MACBOOK_TOKEN)
    await h.send("only macbook online", thread_id=topics["all_agents"])
    assert h.db.task(2)["target_agent"] == "macbook-worker"
    h.register(MINI_TOKEN)
    await h.send("both online", thread_id=topics["all_agents"])
    assert h.db.task(3)["target_agent"] == "mini-worker"
    assert h.db.task(1)["conversation_id"] == h.db.task(3)["conversation_id"]


async def test_commands_content(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)
    await h.send("/status", thread_id=topics["mac_mini"])
    status = h.bot.sent()[-1]["text"]
    assert "🐢 Shelly (mini): online, idle" in status and "🐙 Inky (MacBook): never connected" in status
    assert "Selfheal: no open incidents" in status and "read_only" not in status
    await h.send("/status full", thread_id=topics["mac_mini"])
    full = h.bot.sent()[-1]["text"]
    assert "🐢 Shelly: online" in full and "schema v" in full and "read_only" not in full
    await h.send("/topics", thread_id=topics["mac_mini"])
    last = h.bot.sent()[-1]
    assert "Topics" in last["text"]
    markup = json.loads(h.db.outbound()[-1]["reply_markup"])
    names = [b[0]["text"] for b in markup["inline_keyboard"]]
    assert names[:4] == ["All Agents", "Mac mini", "MacBook Pro", "Alerts & Approvals"]
    await h.send("/context", thread_id=topics["mac_mini"])
    ctx = h.bot.sent()[-1]["text"]
    assert "Mac mini" in ctx and "~/agent-workspaces/conversations/" in ctx
    await h.send("/help@ExampleHarborBot", thread_id=topics["mac_mini"])
    help_ = h.bot.sent()[-1]["text"]
    assert "/mini <message>" in help_ and "/help more" in help_ and "Phase" not in help_
    assert len(help_.splitlines()) <= 12
    await h.send("/help more", thread_id=topics["mac_mini"])
    assert "/task <n>" in h.bot.sent()[-1]["text"] and "/context" in h.bot.sent()[-1]["text"]


async def test_alerts_topic_does_not_create_tasks(tmp_path, _awareness_switches_legacy):
    """Old behaviour with chat_prompt_v2 off; on (production default since task 0131, design 3.7)
    a message there is a normal chat turn."""
    import os

    from agent_harbor.awareness import switches as SW

    p = _awareness_switches_legacy
    p.write_text(json.dumps({**json.loads(p.read_text()), "chat_prompt_v2": False}))
    SW.set_path(p)
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("hello?", thread_id=topics["alerts"])
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 0
    assert "alerts and approvals" in h.bot.sent()[-1]["text"]
    p.write_text(json.dumps({**json.loads(p.read_text()), "chat_prompt_v2": True}))
    os.utime(p, ns=(p.stat().st_mtime_ns + 10**9, p.stat().st_mtime_ns + 10**9))
    await h.send("and now?", thread_id=topics["alerts"])
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 1


async def test_long_reply_is_split(tmp_path):
    from agent_harbor.gateway.telegram_gateway import split_text

    parts = split_text("x" * 9000)
    assert len(parts) == 3 and all(len(p) <= 4000 for p in parts) and "".join(parts) == "x" * 9000
