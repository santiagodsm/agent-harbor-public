"""Task 0021 (2026-10-27): bot commands (/mini /inky /stop /new /selfheal /topics /status /tasks
/help, unknown commands), the setMyCommands menu, @mini routing in the main chat, and
self-healing bot topics (closed -> reopened, deleted -> recreated, ids repointed everywhere)."""

from __future__ import annotations

import dataclasses
import json

import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, STRANGER, Harness, msg_update
from telegram import Update
from telegram.error import BadRequest

from agent_harbor import agents, incidents
from agent_harbor.gateway.telegram_gateway import agent_commands, menu_commands
from agent_harbor.gateway.topic_repair import topic_error

MENU = [
    "status",
    "mini",
    "inky",
    "stop",
    "new",
    "projects",
    "topics",
    "selfheal",
    "matters",
    "find",
    "files",
    "inbox",
    "rules",
    "profile",
    "memory",
    "instructions",
    "trackers",
    "failures",  # task 0100 (F1)
    "subscriptions",  # task 0114 (S3)
    "actions",  # task 0115 (S4)
    "settings",
    "usage",  # task 0141
    "model",  # task 0141
    "reprocess",
    "tasks",
    "help",
]


def pilot_texts(h) -> list[str]:
    return [d["text"] for d in h.bot.sent()]


def topic_cb(bot, update_id: int, data: str, user_id: int = AUTH) -> Update:
    return Update.de_json(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"cb{update_id}",
                "chat_instance": "ci",
                "data": data,
                "from": {"id": user_id, "is_bot": False, "first_name": "U"},
                "message": {
                    "message_id": 5,
                    "date": 0,
                    "chat": {"id": user_id, "type": "private"},
                    "text": "x",
                },
            },
        },
        bot,
    )


def fail_threads(h, threads: dict[int, str], also_create: str | None = None) -> None:
    """sendMessage into a thread in `threads` raises BadRequest(<text>); createForumTopic raises
    `also_create` when given."""
    real = h.bot._post

    async def post(endpoint, data=None, **kw):
        d = dict(data or {})
        if endpoint == "sendMessage" and d.get("message_thread_id") in threads:
            h.bot.calls.append((endpoint + ":refused", d))
            raise BadRequest(threads[d["message_thread_id"]])
        if endpoint == "createForumTopic" and also_create:
            h.bot.calls.append((endpoint + ":refused", d))
            raise BadRequest(also_create)
        return await real(endpoint, data, **kw)

    with h.bot._unfrozen():
        h.bot._post = post


def complete(client, lease, **kw):
    body = {"fencing_token": lease["fencing_token"], "status": "completed", "result": "ok", **kw}
    r = client.post(f"/v1/executions/{lease['execution_id']}/complete", json=body)
    assert r.status_code == 200, r.text


# ---- registry-driven agent commands + menu --------------------------------------------------------


def test_agent_commands_come_from_the_registry(tmp_path):
    assert agent_commands() == {"mini": "mini-worker", "inky": "macbook-worker"}
    assert [c for c, _ in menu_commands()] == MENU
    assert "agents" not in [c for c, _ in menu_commands()]  # hidden alias of /status
    # a new registry entry gets its command without code changes
    data = json.loads(agents.REGISTRY_PATH.read_text())
    data["agents"].append(
        {
            "agent_id": "family-worker",
            "name": "Coral",
            "emoji": "🪸",
            "machine": "Mac mini",
            "command": "coral",
        }
    )
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(data))
    reg = agents.load_registry(path)
    assert reg["family-worker"].command == "coral"
    # broken registries fail closed
    data["agents"][-1]["command"] = "Bad-Name"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        agents.load_registry(path)
    data["agents"][-1]["command"] = "mini"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        agents.load_registry(path)


async def test_set_my_commands_registers_the_menu(tmp_path):
    h = Harness(tmp_path)
    assert await h.gw.register_commands()
    calls = [d for e, d in h.bot.calls if e == "setMyCommands"]
    assert len(calls) == 2  # default scope and all private chats
    for d in calls:
        cmds = d["commands"]
        cmds = (
            json.loads(cmds)
            if isinstance(cmds, str)
            else [c.to_dict() if hasattr(c, "to_dict") else c for c in cmds]
        )
        assert [c["command"] for c in cmds] == MENU
        assert all(0 < len(c["description"]) <= 256 for c in cmds)
    scopes = [d["scope"] for d in calls]
    scopes = [
        json.loads(s) if isinstance(s, str) else (s.to_dict() if hasattr(s, "to_dict") else s) for s in scopes
    ]
    assert [s["type"] for s in scopes] == ["default", "all_private_chats"]


# ---- /mini /inky and @mini ------------------------------------------------------------------------


async def test_agent_command_from_any_topic_replies_there(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    h.register(MACBOOK_TOKEN)
    await h.send("/mini how is docker?", thread_id=topics["macbook"])  # the MacBook topic
    t = h.db.task(1)
    assert t["target_agent"] == "mini-worker" and t["kind"] == "chat" and t["prompt"] == "how is docker?"
    await h.send("/inky@ExampleHarborBot list my desktop", thread_id=topics["mac_mini"])
    assert h.db.task(2)["target_agent"] == "macbook-worker"
    lease = mini.post("/v1/lease/next").json()["task"]
    complete(mini, lease, result="docker is fine")
    await h.gw.flush_outbox()
    last = h.bot.sent()[-1]
    assert last["text"] == "🐢 Shelly: docker is fine" and last["message_thread_id"] == topics["macbook"]
    # without a message: a usage line, no task
    await h.send("/inky", thread_id=topics["all_agents"])
    assert "Usage: /inky <message>" in h.bot.sent()[-1]["text"]
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 2


async def test_at_mini_typed_in_full_routes_in_general_and_all_agents(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)
    h.register(MACBOOK_TOKEN)
    # even with planning on, an explicit target is a plain chat
    h.service.cfg = dataclasses.replace(h.cfg, all_agents_planning=True)
    await h.send("@inky hello")  # General: no message_thread_id
    await h.send("@mini hello")
    await h.send("@inky hello", thread_id=topics["all_agents"])
    await h.send("Inky: hello", thread_id=topics["all_agents"])
    rows = [h.db.task(i) for i in range(1, 5)]
    assert [r["target_agent"] for r in rows] == [
        "macbook-worker",
        "mini-worker",
        "macbook-worker",
        "macbook-worker",
    ]
    assert all(r["kind"] == "chat" and r["prompt"] == "hello" for r in rows)


# ---- unknown commands ---------------------------------------------------------------------------------


async def test_unknown_command_never_reaches_a_worker(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)
    for cmd in ("/agentz", "/compact", "/history 3", "/topicsx@ExampleHarborBot"):
        assert await h.send(cmd, thread_id=topics["mac_mini"]) == "processed"
        assert "Unknown command" in h.bot.sent()[-1]["text"] and "/help" in h.bot.sent()[-1]["text"]
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 0
    await h.send("/Users/laptopowner/notes.txt what is in it?", thread_id=topics["mac_mini"])  # a path
    assert h.db.task(1)["prompt"].startswith("/Users/laptopowner/notes.txt")


# ---- /stop ----------------------------------------------------------------------------------------------


async def test_stop_cancels_the_latest_task_of_this_topic_only(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mac = h.register(MACBOOK_TOKEN)
    await h.send("first long job about the photo library", thread_id=topics["macbook"])  # 1
    mac.post("/v1/lease/next")
    await h.send("second job in all agents", thread_id=topics["all_agents"])  # 2, other topic
    await h.send("third job please summarize my downloads folder today", thread_id=topics["macbook"])  # 3
    await h.send("/stop", thread_id=topics["macbook"])
    text = h.bot.sent()[-1]["text"]
    assert h.db.task(3)["status"] == "cancelled"
    assert h.db.task(1)["status"] != "cancelled" and h.db.task(2)["status"] != "cancelled"
    assert "🐙 Inky" in text and '"third job please summarize my downloads folder today"' in text
    assert "0003" not in text and "task" not in text.lower()
    await h.send("/stop", thread_id=topics["macbook"])
    # a running turn: WP5's Stop answer ("Stopped." plus any text so far; stream_replies is on)
    assert h.db.task(1)["status"] == "cancelled" and h.bot.sent()[-1]["text"].startswith("🐬 Pilot: Stopped.")
    await h.send("/stop", thread_id=topics["macbook"])
    assert "Nothing is running or queued here." in h.bot.sent()[-1]["text"]
    assert h.db.task(2)["status"] == "queued" or h.db.task(2)["status"] == "assigned"
    await h.send("/stop 2", thread_id=topics["macbook"])  # a number: anywhere, like /cancel
    assert h.db.task(2)["status"] == "cancelled"
    await h.send("/cancel 99", thread_id=topics["macbook"])  # hidden alias still works
    assert "no such task" in h.bot.sent()[-1]["text"]


# ---- /new ------------------------------------------------------------------------------------------------


async def test_new_excludes_older_history_and_session_from_the_next_task(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    mm = topics["mac_mini"]
    await h.send("my secret word is pineapple", thread_id=mm)
    l1 = mini.post("/v1/lease/next").json()["task"]
    complete(mini, l1, result="noted", session_id="sess-old")
    await h.send("still remember?", thread_id=mm)  # queued before /new, finishes after it
    l2 = mini.post("/v1/lease/next").json()["task"]
    assert l2["session_id"] == "sess-old"
    await h.send("/new", thread_id=mm)
    assert h.bot.sent()[-1]["text"].startswith("🐬 Pilot: New conversation")
    complete(mini, l2, result="yes", session_id="sess-old-2")  # late: must not revive the old context
    await h.send("what was my secret word?", thread_id=mm)
    l3 = mini.post("/v1/lease/next").json()["task"]
    assert l3["session_id"] is None  # fresh Claude session
    recent = [m["text"] for m in l3["context"]["recent_messages"]]
    assert recent[-1] == "what was my secret word?"
    assert [m for m in recent if "pineapple" in m or "remember" in m or m.endswith("yes")] == []
    assert l3["context"]["summary"] is None
    # nothing deleted: the history still has it
    cid = l3["conversation_id"]
    assert any("pineapple" in r["text"] for r in h.db.history(cid, 50))
    assert {s["status"] for s in h.db.sessions(cid)} == {"retired"}
    # the new conversation's own session is kept from here on
    complete(mini, l3, result="I don't know", session_id="sess-new")
    await h.send("and now?", thread_id=mm)
    assert mini.post("/v1/lease/next").json()["task"]["session_id"] == "sess-new"


async def test_new_keeps_project_binding(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    from agent_harbor.project_topics import ProjectRef, bind_project

    ref = ProjectRef(machine="macbook-worker", name="p1", path="/Users/laptopowner/Projects/p1")
    bind_project(h.db, "personal", AUTH, ref, 777, f"telegram:{AUTH}")
    await h.send("/new", thread_id=777)
    assert "project stays bound" in h.bot.sent()[-1]["text"]
    assert h.db.one("SELECT * FROM project_binding WHERE message_thread_id=777") is not None


# ---- /selfheal ----------------------------------------------------------------------------------------


async def test_selfheal_lists_incidents_in_the_selfheal_topic(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("/selfheal", thread_id=topics["all_agents"])
    assert "No open incidents." in h.bot.sent()[-1]["text"]
    for i in range(12):
        incidents.record_event(
            h.db, incidents.harbor_event(f"svc{i}", "offline", "warning", f"svc{i} down", "msg", f"svc{i}:x")
        )
    sh = await h.gw.incidents.ensure_topic()
    await h.gw.flush_outbox()
    await h.send("/selfheal", thread_id=topics["all_agents"])
    sent = h.bot.sent()
    listing = next(d for d in reversed(sent) if "Open incidents" in d["text"])
    assert listing["message_thread_id"] == sh["message_thread_id"]
    assert listing["text"].count("\n#") + listing["text"].count(" #") >= 10
    assert len([ln for ln in listing["text"].splitlines() if "down" in ln]) == 10  # max 10
    assert sent[-1]["message_thread_id"] == topics["all_agents"]
    assert "Selfheal topic" in sent[-1]["text"]
    await h.send("/status", thread_id=topics["all_agents"])
    assert "Selfheal: 12 open, see /selfheal" in h.bot.sent()[-1]["text"]  # task 0133 line (0138)


# ---- /topics + self-healing topics ---------------------------------------------------------------------


def topic_buttons(h) -> dict[str, str]:
    markup = json.loads(h.db.outbound()[-1]["reply_markup"])
    return {b[0]["text"]: b[0]["callback_data"] for b in markup["inline_keyboard"]}


async def test_topics_button_recreates_a_deleted_topic_and_moves_every_reference(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    old = topics["macbook"]
    await h.send("hello inky", thread_id=old)  # a conversation + queued task in that topic
    conv = h.db.conversation_for(AUTH, old, "macbook", "MacBook Pro", "macbook-worker")
    await h.send("/topics", thread_id=topics["all_agents"])
    data = topic_buttons(h)["MacBook Pro"]
    fail_threads(h, {old: "Message thread not found"})
    await h.gw.handle_update(topic_cb(h.bot, 5001, data))
    new = h.db.topic_by_key(AUTH, "macbook")["message_thread_id"]
    assert new != old
    assert h.db.conversation(conv["conversation_id"])["message_thread_id"] == new
    assert h.service.topic_for(AUTH, new).key == "macbook"  # routing follows
    assert h.bot.sent()[-1]["message_thread_id"] == new and "MacBook Pro: here." in h.bot.sent()[-1]["text"]
    answers = [d for e, d in h.bot.calls if e == "answerCallbackQuery"]
    assert "created it again" in answers[-1]["text"]
    # a reply for the old thread queued later still reaches the new topic
    h.service.reply(AUTH, old, "late note")
    await h.gw.flush_outbox()
    assert h.bot.sent()[-1]["message_thread_id"] == new


async def test_topics_button_reopens_a_closed_topic(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("/topics")
    data = topic_buttons(h)["Mac mini"]
    closed = {topics["mac_mini"]: "TOPIC_CLOSED"}
    real = h.bot._post

    async def post(endpoint, d=None, **kw):
        if endpoint == "reopenForumTopic":
            closed.clear()
        if endpoint == "sendMessage" and (d or {}).get("message_thread_id") in closed:
            raise BadRequest("Bad Request: TOPIC_CLOSED")
        return await real(endpoint, d, **kw)

    with h.bot._unfrozen():
        h.bot._post = post
    n_create = len([1 for e, _ in h.bot.calls if e == "createForumTopic"])
    await h.gw.handle_update(topic_cb(h.bot, 5002, data))
    assert [e for e, _ in h.bot.calls].count("reopenForumTopic") == 1
    assert len([1 for e, _ in h.bot.calls if e == "createForumTopic"]) == n_create
    assert h.bot.sent()[-1]["message_thread_id"] == topics["mac_mini"]


async def test_topics_button_refused_for_a_stranger(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    await h.send("/topics")
    data = topic_buttons(h)["Mac mini"]
    n = len(h.bot.calls)
    assert await h.gw.handle_update(topic_cb(h.bot, 5003, data, user_id=STRANGER)) == "rejected"
    assert len(h.bot.calls) == n


async def test_outbox_recreates_deleted_topic_once_then_falls_back_to_main_chat(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    old = topics["alerts"]
    # 1) recreate works: the alert lands in the new Alerts topic
    fail_threads(h, {old: "Bad Request: message thread not found"})
    h.service.alert(AUTH, "disk almost full")
    await h.gw.flush_outbox()
    new = h.db.topic_by_key(AUTH, "alerts")["message_thread_id"]
    assert new != old and h.bot.sent()[-1]["message_thread_id"] == new
    assert "disk almost full" in h.bot.sent()[-1]["text"]
    # 2) the new topic is gone too and Telegram refuses to create topics: main chat + note,
    #    exactly one create attempt (no loop), message not lost
    h2 = h
    h.clock.advance(31 * 60)  # past the breaker window: one more recreate is allowed
    fail_threads(h2, {new: "message thread not found"}, also_create="not enough rights")
    h2.service.alert(AUTH, "second alert")
    await h2.gw.flush_outbox()
    tail = h2.bot.sent()[-2:]
    assert (
        tail[0]["message_thread_id"] is None
        and "Could not reach the topic Alerts & Approvals" in tail[0]["text"]
    )
    assert tail[1]["message_thread_id"] is None and "second alert" in tail[1]["text"]
    assert [e for e, _ in h2.bot.calls].count("createForumTopic:refused") == 1
    assert h2.db.outbound()[-1]["status"] == "sent"


def test_topic_error_classification():
    assert topic_error(BadRequest("Message thread not found")) == "deleted"
    assert topic_error(BadRequest("TOPIC_DELETED")) == "deleted"
    assert topic_error(BadRequest("TOPIC_CLOSED")) == "closed"
    assert topic_error(BadRequest("Can't parse entities")) is None
    assert topic_error(ValueError("thread not found")) is None


# ---- /status /tasks /help -------------------------------------------------------------------------------


async def test_status_summary_and_agents_alias(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mac = h.register(MACBOOK_TOKEN)
    await h.send("job", thread_id=topics["macbook"])
    mac.post("/v1/lease/next")
    await h.send("/status", thread_id=topics["all_agents"])
    text = h.bot.sent()[-1]["text"]
    lines = text.splitlines()
    assert lines[0] == "🐬 Pilot: 🐢 Shelly (mini): never connected"
    assert lines[1] == "🐙 Inky (MacBook): online, 1 running"
    assert lines[2].startswith("Backup:") and lines[3].startswith("Selfheal:")
    await h.send("/agents", thread_id=topics["all_agents"])
    assert h.bot.sent()[-1]["text"] == text
    h.clock.advance(3600)
    await h.send("/status", thread_id=topics["all_agents"])
    assert "🐙 Inky (MacBook): offline, seen 1.0 h ago" in h.bot.sent()[-1]["text"]


async def test_tasks_shows_only_running_and_queued(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("/tasks")
    assert h.bot.sent()[-1]["text"] == "🐬 Pilot: Nothing running."
    await h.send("check disk space", thread_id=topics["mac_mini"])
    h.clock.advance(180)
    await h.send("/tasks")
    assert h.bot.sent()[-1]["text"] == "🐬 Pilot: Queued: 🐢 Shelly (offline), 'check disk space' (3 min)"


async def test_projects_and_agents_commands_not_forwarded(tmp_path):
    """Regression: /agents used to fall through to Claude Code's own /agents."""
    h = Harness(tmp_path)
    await h.start()
    await h.gw.handle_update(msg_update(h.bot, 6001, "/agents"))
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 0
