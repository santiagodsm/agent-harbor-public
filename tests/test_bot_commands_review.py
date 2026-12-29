"""Task 0021 review fixes (2026-10-27): topic-repair circuit breaker, network errors on topic
creation, incident threads, /stop scope, command parsing, /new working folder, /projects popup,
typing fallback, /tasks order."""

from __future__ import annotations

import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness
from telegram.error import BadRequest, NetworkError
from test_wp4_net_projects import pick_update, report_macbook, setup_projects

from agent_harbor import incidents
from agent_harbor.gateway.telegram_gateway import MAX_SEND_ATTEMPTS, command_word
from agent_harbor.project_topics import pick_token
from agent_harbor.worker import runner_claude


def fail_all_topics(h, create_error: Exception | None = None) -> None:
    """Every sendMessage/sendChatAction into ANY topic (also freshly created ones) is refused with
    "message thread not found"; createForumTopic raises `create_error` when given."""
    real = h.bot._post

    async def post(endpoint, data=None, **kw):
        d = dict(data or {})
        if endpoint in ("sendMessage", "sendChatAction") and d.get("message_thread_id") is not None:
            h.bot.calls.append((endpoint + ":refused", d))
            raise BadRequest("Bad Request: message thread not found")
        if endpoint == "createForumTopic" and create_error is not None:
            h.bot.calls.append((endpoint + ":refused", d))
            raise create_error
        return await real(endpoint, data, **kw)

    with h.bot._unfrozen():
        h.bot._post = post


def count(h, endpoint: str) -> int:
    return [e for e, _ in h.bot.calls].count(endpoint)


def notes(h) -> list[dict]:
    return [d for d in h.bot.sent() if "Could not reach the topic" in d["text"]]


# ---- 1. circuit breaker --------------------------------------------------------------------------------


async def test_breaker_stops_topic_spam_when_fresh_topics_keep_failing(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    base = count(h, "createForumTopic")
    fail_all_topics(h)
    for i in range(5):
        h.service.alert(AUTH, f"alert {i}")
        await h.gw.flush_outbox()
    # one recreate in total (not one per message), one note, every alert in the main chat
    assert count(h, "createForumTopic") - base == 1
    assert len(notes(h)) == 1
    main = [d["text"] for d in h.bot.sent() if d["message_thread_id"] is None]
    assert all(any(f"alert {i}" in t for t in main) for i in range(5))
    assert all(r["status"] == "sent" for r in h.db.outbound())
    # while tripped the dead topic is not even tried: alerts 2..4 never hit the topic
    refused = [d for e, d in h.bot.calls if e == "sendMessage:refused"]
    assert len(refused) == 2  # alert 0 (old thread) + alert 0 retried in the fresh thread
    # a restart keeps the limit (last recreate is read from the audit log): still no new topic
    h2 = h.reopen()
    with h2.bot._unfrozen():
        h2.bot._thread_id = 600  # the restarted fake bot must not hand out ids already in use
    fail_all_topics(h2)
    h2.service.alert(AUTH, "after restart")
    await h2.gw.flush_outbox()
    assert count(h2, "createForumTopic") == 0
    assert h2.bot.sent()[-1]["message_thread_id"] is None and "after restart" in h2.bot.sent()[-1]["text"]
    # after the window, one more recreate is allowed
    h2.clock.advance(31 * 60)
    h2.service.alert(AUTH, "later")
    await h2.gw.flush_outbox()
    assert count(h2, "createForumTopic") == 1


async def test_refused_create_trips_breaker_no_create_per_message(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    fail_all_topics(h, create_error=BadRequest("not enough rights to create a topic"))
    for i in range(4):
        h.service.alert(AUTH, f"alert {i}")
        await h.gw.flush_outbox()
    assert count(h, "createForumTopic:refused") == 1
    assert len(notes(h)) == 1


# ---- 5. network error on createForumTopic --------------------------------------------------------------


async def test_network_error_on_create_keeps_row_pending_until_attempt_limit(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    fail_all_topics(h, create_error=NetworkError("connection reset"))
    h.service.alert(AUTH, "disk almost full")
    for n in range(1, MAX_SEND_ATTEMPTS):
        await h.gw.flush_outbox()
        row = h.db.outbound()[-1]
        assert row["status"] == "pending" and row["attempts"] == n
        assert row["message_thread_id"] is not None  # not rerouted to the main chat
        assert not [d for d in h.bot.sent() if "disk almost full" in d["text"]]
    await h.gw.flush_outbox()  # the last attempt: main chat, with the note
    row = h.db.outbound()[-1]
    assert row["status"] == "sent"
    last = h.bot.sent()[-1]
    assert last["message_thread_id"] is None and "disk almost full" in last["text"]
    assert len(notes(h)) == 1


# ---- 6. incident threads -------------------------------------------------------------------------------


async def test_gone_incident_thread_falls_back_to_selfheal_topic(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    incidents.record_event(
        h.db, incidents.harbor_event("svc", "offline", "warning", "svc down", "m", "svc:x")
    )
    sh = await h.gw.incidents.ensure_topic()
    await h.gw.flush_outbox()
    iid = h.db.query("SELECT incident_id FROM incident")[0][0]
    h.db.save_topic(AUTH, f"{incidents.THREAD_PREFIX}{iid}", 900, "svc down", "mini-worker")
    with h.db.tx() as c:
        c.execute("UPDATE incident SET own_thread_id=900 WHERE incident_id=?", (iid,))
    real = h.bot._post

    async def post(endpoint, data=None, **kw):
        if endpoint == "sendMessage" and (data or {}).get("message_thread_id") == 900:
            h.bot.calls.append((endpoint + ":refused", dict(data)))
            raise BadRequest("Message thread not found")
        return await real(endpoint, data, **kw)

    with h.bot._unfrozen():
        h.bot._post = post
    base = count(h, "createForumTopic")
    h.service.reply(AUTH, 900, "Shelly: looked at it", None)
    h.service.reply(AUTH, 900, "Shelly: second note", None)
    await h.gw.flush_outbox()
    assert count(h, "createForumTopic") == base  # never recreated
    tail = h.bot.sent()[-2:]
    assert [d["message_thread_id"] for d in tail] == [sh["message_thread_id"]] * 2
    assert "looked at it" in tail[0]["text"] and "second note" in tail[1]["text"]
    assert count(h, "sendMessage:refused") == 1  # the second post was moved before sending
    assert h.db.one("SELECT own_thread_id FROM incident WHERE incident_id=?", (iid,))[0] is None
    assert h.db.topic_by_thread(AUTH, 900) is None


# ---- 7. /projects popup --------------------------------------------------------------------------------


async def test_projects_popup_says_main_chat_when_topic_unreachable(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    _, mac = setup_projects(h, tmp_path)
    report_macbook(h, mac)
    data = pick_token("macbook-worker", "Sample App")
    await h.gw.handle_update(pick_update(h.bot, 920, data))
    fail_all_topics(h, create_error=BadRequest("not enough rights"))
    await h.gw.handle_update(pick_update(h.bot, 921, data))
    answer = [d for e, d in h.bot.calls if e == "answerCallbackQuery"][-1]["text"]
    assert "main chat" in answer and "exists" not in answer
    assert h.bot.sent()[-1]["message_thread_id"] is None and "still here" in h.bot.sent()[-1]["text"]


# ---- 2. /stop ignores pipeline follow-ups --------------------------------------------------------------


async def test_stop_ignores_review_pipeline_followups(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mac = topics["macbook"]
    await h.send("please look at my photos", thread_id=mac)  # task 1, the owner's
    cid = h.db.task(1)["conversation_id"]
    # a pipeline follow-up (like review.py's fix/sync dev tasks): parent set, spawned_by NULL
    fid = h.db.create_task(cid, "Fix review findings", "macbook-worker", parent_task_id=1)
    assert h.db.latest_open_task(cid)["task_id"] == 1
    await h.send("/stop", thread_id=mac)
    assert h.db.task(1)["status"] == "cancelled"
    assert h.db.task(fid)["status"] != "cancelled"


# ---- 3. command parsing --------------------------------------------------------------------------------


def test_command_word_parsing():
    assert command_word("/stop") == ("stop", "")
    assert command_word("/mini hi there") == ("mini", "hi there")
    assert command_word("/mini\nhi") == ("mini", "hi")
    assert command_word("/tasks@ExampleHarborBot") == ("tasks@ExampleHarborBot", "")
    for text in ("/ hi", "/", "/tmp is full", "/Users/laptopowner/x", "/usr/local/bin", "/var", "/Volumes x"):
        assert command_word(text) is None, text
    assert command_word("hello /stop") is None


async def test_path_like_and_spaced_slash_messages_reach_the_worker(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    for n, text in enumerate(("/tmp is full", "/ hi", "/etc/hosts has a typo"), start=1):
        await h.send(text, thread_id=topics["mac_mini"])
        assert h.db.task(n)["prompt"] == text
    assert not [d for d in h.bot.sent() if "Unknown command" in d["text"]]


# ---- 4. /new gives a fresh working folder --------------------------------------------------------------


async def test_new_conversation_gets_its_own_worker_folder(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    cfg = h.worker_cfg()
    await h.send("first", thread_id=topics["mac_mini"])
    l1 = mini.post("/v1/lease/next").json()["task"]
    assert l1["conversation_reset"] == 0
    d1 = runner_claude.conversation_dir(cfg, l1["conversation_id"], l1["conversation_reset"])
    assert d1.name == str(l1["conversation_id"])  # unchanged for topics that never used /new
    (d1 / "notes.md").write_text("old")
    # the first turn finishes (chat turns of one topic run one at a time, task 0130 WP1)
    done = {
        "fencing_token": l1["fencing_token"],
        "status": "completed",
        "result": "ok",
        "session_id": "s-1",
        "cost_usd": 0.01,
        "num_turns": 1,
        "claude_version": "2.1.310",
    }
    assert mini.post(f"/v1/executions/{l1['execution_id']}/complete", json=done).status_code == 200
    await h.send("/new", thread_id=topics["mac_mini"])
    await h.send("second", thread_id=topics["mac_mini"])
    l2 = mini.post("/v1/lease/next").json()["task"]
    assert l2["conversation_reset"] > 0
    d2 = runner_claude.conversation_dir(cfg, l2["conversation_id"], l2["conversation_reset"])
    assert d2 != d1 and d2.name == f"{l2['conversation_id']}-new{l2['conversation_reset']}"
    assert not (d2 / "notes.md").exists()


# ---- 8. typing fallback --------------------------------------------------------------------------------


async def test_typing_sends_chat_level_even_when_topic_call_fails(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    fail_all_topics(h)
    with pytest.raises(BadRequest):
        await h.gw._send_typing(AUTH, 777)
    assert count(h, "sendChatAction:refused") == 1
    chat_level = [d for e, d in h.bot.calls if e == "sendChatAction" and d.get("message_thread_id") is None]
    assert len(chat_level) == 1


# ---- 9. /tasks newest first ----------------------------------------------------------------------------


async def test_tasks_newest_first_with_more_count(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    h.register(MACBOOK_TOKEN)
    for i in range(17):
        await h.send(f"job number {i:02d}", thread_id=topics["macbook"])
    await h.send("/tasks")
    lines = h.bot.sent()[-1]["text"].splitlines()
    assert "job number 16" in lines[0] and "job number 02" in lines[14]
    assert lines[-1] == "+2 more"
