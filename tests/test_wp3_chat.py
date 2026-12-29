"""WP3 (night 2026-10-26): agent identity (Shelly / Inky), task numbers hidden in normal chat,
no "working…" placeholder, mini-first routing, and the bot's own topic service updates ignored."""

from __future__ import annotations

import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, STRANGER, Harness
from telegram import Update

from agent_harbor import agents
from agent_harbor.config import AGENT_LABELS
from agent_harbor.coordinator.service import pilot_says, says, shown_task

# ---- registry + formatting ----------------------------------------------------------------------


def test_registry_names_come_from_data():
    assert agents.display_name("mini-worker") == "🐢 Shelly"
    assert agents.display_name("macbook-worker") == "🐙 Inky"
    assert agents.display_name(None) == "🐬 Pilot"
    assert agents.default_agent() == "mini-worker"
    assert agents.preference()[0] == "mini-worker"
    # the worker passes this label to its Claude session: it learns its own name
    assert AGENT_LABELS == {
        "mini-worker": "Mac mini agent Shelly",
        "macbook-worker": "MacBook Pro agent Inky",
    }
    ident = agents.identity_payload("macbook-worker")
    assert ident["name"] == "Inky" and ident["emoji"] == "🐙" and "You are Inky" in ident["intro"]


def test_registry_needs_exactly_one_default(tmp_path):
    bad = tmp_path / "agents.json"
    bad.write_text('{"agents": [{"agent_id": "a", "name": "A", "emoji": "x", "machine": "m"}]}')
    with pytest.raises(ValueError):
        agents.load_registry(bad)


def test_prefix_and_task_number_rules():
    assert says("mini-worker", "hi") == "🐢 Shelly: hi"
    assert says("macbook-worker", "done", 7) == "🐙 Inky (task 0007): done"
    assert says(None, "x", 3) == pilot_says("x", 3) == "🐬 Pilot (task 0003): x"
    # task 0143: no kind shows its task number in his view any more (only /task <n> full)
    for kind in ("chat", "plan", "local", None, "dev", "review"):
        assert shown_task(kind, 5) is None


@pytest.mark.parametrize(
    "text,target,body",
    [
        ("inky: check my downloads", "macbook-worker", "check my downloads"),
        ("Shelly, how is docker?", "mini-worker", "how is docker?"),
        ("@macbook prefer the laptop", "macbook-worker", "prefer the laptop"),
        ("@mini hi", "mini-worker", "hi"),
        ("mini is slow today?", None, "mini is slow today?"),  # bare word: not a target
        ("inky:", None, "inky:"),  # nothing after it
        ("hello there", None, "hello there"),
    ],
)
def test_explicit_target(text, target, body):
    assert agents.parse_explicit_target(text) == (target, body)


@pytest.mark.parametrize(
    "text,target",
    [
        ("is my MacBook battery healthy?", "macbook-worker"),
        ("what's open on this laptop", "macbook-worker"),
        ("fine-tune a small model on my notes", "macbook-worker"),
        ("run a 70b model with mlx", "macbook-worker"),
        ("how much disk is free on the mac mini?", None),
        ("is the local llm on the server up?", None),  # mini hint wins
        ("what's the weather", None),
    ],
)
def test_route_hints(text, target):
    assert agents.hinted_agent(text) == target


# ---- routing + chat UX through the gateway ------------------------------------------------------


async def test_mini_first_and_macbook_only_when_asked(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)
    h.register(MACBOOK_TOKEN)
    aa = topics["all_agents"]
    await h.send("hello", thread_id=aa)
    await h.send("how is my MacBook battery?", thread_id=aa)
    await h.send("fine-tune a 30b model on my notes", thread_id=aa)
    await h.send("inky: list my desktop", thread_id=aa)
    await h.send("shelly: is my macbook backed up?", thread_id=aa)  # explicit beats the hint
    await h.send("how is my macbook?", thread_id=topics["mac_mini"])  # machine topic beats the hint
    targets = [h.db.task(i)["target_agent"] for i in range(1, 7)]
    assert targets == [
        "mini-worker",
        "macbook-worker",
        "macbook-worker",
        "macbook-worker",
        "mini-worker",
        "mini-worker",
    ]
    assert h.db.task(4)["prompt"] == "list my desktop"


async def test_no_working_placeholder_only_typing(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)
    n = len(h.bot.sent())
    await h.send("hello", thread_id=topics["all_agents"])
    assert len(h.bot.sent()) == n  # nothing until the answer
    assert not any("working" in o["text"] for o in h.db.outbound())
    actions = [d for e, d in h.bot.calls if e == "sendChatAction"]
    assert [(a["chat_id"], a["action"], a.get("message_thread_id")) for a in actions] == [
        (AUTH, "typing", topics["all_agents"]),
        (AUTH, "typing", None),  # chat-level fallback (task 0020)
    ]


async def test_macbook_offline_queues_with_clear_note(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)  # the mini is online, the MacBook is not
    await h.send("is my MacBook backed up?", thread_id=topics["all_agents"])
    t = h.db.task(1)
    assert t["target_agent"] == "macbook-worker" and t["status"] == "queued"  # never moved to the mini
    note = h.bot.sent()[-1]["text"]
    assert note.startswith("🐬 Pilot: 🐙 Inky (the MacBook Pro) is offline; queued")
    assert "/stop here drops it" in note and "/stop 1" not in note  # task 0143: no task number
    assert not [d for e, d in h.bot.calls if e == "sendChatAction"]


async def test_mini_offline_falls_back_to_macbook_for_default_chat(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MACBOOK_TOKEN)
    await h.send("hello", thread_id=topics["all_agents"])
    assert h.db.task(1)["target_agent"] == "macbook-worker"


async def test_dev_task_ack_is_plain(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    c = h.client(MACBOOK_TOKEN)
    assert (
        c.post("/v1/register", json={"protocol_version": 1, "capabilities": {"dev": True}}).status_code == 200
    )
    await h.send("/dev agent-harbor-sandbox fix the readme", thread_id=topics["all_agents"])
    text = h.bot.sent()[-1]["text"]
    # task 0143: no task number or branch name in his view
    assert text.startswith("🐬 Pilot: Started a code change to agent-harbor-sandbox")
    assert "🐙 Inky" in text and "task/" not in text and "0001" not in text


async def test_chat_reply_prefixed_without_number_and_lease_carries_identity(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    await h.send("hello", thread_id=topics["mac_mini"])
    lease = mini.post("/v1/lease/next").json()["task"]
    assert lease["agent"]["name"] == "Shelly" and lease["agent"]["emoji"] == "🐢"
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": "hi there"},
    )
    assert r.status_code == 200, r.text
    await h.gw.flush_outbox()
    assert h.bot.sent()[-1]["text"] == "🐢 Shelly: hi there"


# ---- the bot's own service updates ------------------------------------------------------------------


def topic_created(bot, update_id: int, chat_id: int, from_id: int, is_bot: bool) -> Update:
    return Update.de_json(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id + 10,
                "date": 0,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": from_id, "is_bot": is_bot, "first_name": "B"},
                "message_thread_id": 900,
                "is_topic_message": True,
                "forum_topic_created": {"name": "Project: x", "icon_color": 7322096},
            },
        },
        bot,
    )


def rejected_audits(h) -> int:
    return h.db.query("SELECT COUNT(*) FROM audit_event WHERE result='rejected'")[0][0]


async def test_own_topic_created_updates_are_ignored(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    before = rejected_audits(h)
    # from the bot itself (Telegram reports the bot as the sender of its own topic creation)
    assert await h.gw.handle_update(topic_created(h.bot, 9001, AUTH, 1, True)) == "ignored"
    # same service message attributed to the owner (no text): still not a user message
    assert await h.gw.handle_update(topic_created(h.bot, 9002, AUTH, AUTH, False)) == "ignored"
    assert rejected_audits(h) == before
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 0
    assert h.db.query("SELECT status FROM telegram_update WHERE update_id=9001")[0][0] == "processed"
    # a replay of the same update is a duplicate, and the poll offset still moves past it
    assert await h.gw.handle_update(topic_created(h.bot, 9001, AUTH, 1, True)) == "duplicate"
    assert h.db.next_update_offset() == 9003


async def test_strangers_service_update_still_rejected(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    assert await h.gw.handle_update(topic_created(h.bot, 9101, STRANGER, STRANGER, False)) == "rejected"
