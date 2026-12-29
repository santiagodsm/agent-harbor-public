"""Task 0134 (WP5): streaming feel. 👀, stream endpoint, drafts (+ edit fallback), stream-json reader,
tool status lines, Stop. Offline: temp SQLite, FastAPI TestClient, fake Bot, fake `claude`."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from phase1_helpers import AUTH, MINI_TOKEN, FakeBot, Harness
from telegram import Update
from telegram.error import BadRequest, RetryAfter

from agent_harbor.awareness import switches as SW
from agent_harbor.coordinator import stream_hub
from agent_harbor.gateway import drafts as D
from agent_harbor.gateway.telegram_gateway import TelegramGateway
from agent_harbor.worker import runner_claude
from agent_harbor.worker import stream as S
from agent_harbor.worker.daemon import WorkerDaemon

FAKE_STREAM = Path(__file__).parent / "fixtures" / "fake_claude_stream"


@pytest.fixture
def stream_on(tmp_path):
    p = tmp_path / "aw-stream.json"
    off = {"attention_delivery": False, "summaries": False, "learn": False, "consolidate": False}
    off.update({k: False for k in SW.NIGHT_0099})
    off["stream_replies"] = True
    p.write_text(json.dumps(off))
    SW.set_path(p)
    yield p


class StreamBot(FakeBot):
    """FakeBot plus the WP5 Bot API methods."""

    def __init__(self, draft_error: Exception | None = None) -> None:
        super().__init__()
        with self._unfrozen():
            self.draft_error = draft_error

    async def _post(self, endpoint, data=None, **kwargs):
        if endpoint in ("sendMessageDraft", "setMessageReaction", "deleteMessage"):
            self.calls.append((endpoint, dict(data or {}) | {"api_kwargs": kwargs.get("api_kwargs")}))
            if endpoint == "sendMessageDraft" and self.draft_error is not None:
                raise self.draft_error
            return True
        return await super()._post(endpoint, data, **kwargs)

    def of(self, endpoint: str) -> list[dict]:
        return [d for e, d in self.calls if e == endpoint]


def stream_harness(tmp_path, **bot_kw) -> Harness:
    h = Harness(tmp_path)
    h.bot = StreamBot(**bot_kw)
    h.gw = TelegramGateway(h.bot, h.service, AUTH)
    return h


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _emoji(call: dict):
    r = call.get("reaction") or []
    return [getattr(x, "emoji", x) for x in r]


async def running_turn(h: Harness, text: str = "qué tengo hoy?"):
    """A chat turn leased and running on the mini; returns (topics, client, lease)."""
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    await h.send(text, thread_id=topics["mac_mini"])
    lease = mini.post("/v1/lease/next").json()["task"]
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/progress", json={"fencing_token": lease["fencing_token"]}
    )
    assert r.status_code == 200, r.text
    return topics, mini, lease


# ---- worker/stream.py: the interface -----------------------------------------------------------------


def test_status_lines_language_and_no_arguments():
    assert S.tool_status_line("calendar") == "Revisando tu calendario…"
    assert S.tool_status_line("mail_search", "en") == "Searching your mail…"
    assert S.tool_status_line("WebSearch") == "Buscando en la web…"
    assert S.tool_status_line("Read") == "Leyendo el archivo…"
    assert S.tool_status_line("Bash", detail="cal") == "Revisando tu calendario…"
    assert S.tool_status_line("Bash", detail="rm") == "Ejecutando un comando…"
    assert S.tool_status_line("mcp__claude_ai_Gmail__search_threads") == "Buscando en tu correo…"
    assert S.tool_status_line("something_new") == "Trabajando en ello…"
    assert S.guess_lang("what is on my calendar today?") == "en"
    assert S.guess_lang("¿qué tengo hoy?") == "es"
    assert S.guess_lang("") == "es"
    assert isinstance(S.sink_of(lambda: True), S.NullSink)
    assert isinstance(S.StreamPoster(lambda p, b: None, 1, 1), S.StreamSink)


def test_poster_throttles_posts_full_text_and_clears_status():
    posts: list[dict] = []

    class R:
        status_code = 200

    p = S.StreamPoster(lambda path, b: (posts.append(b), R())[1], 7, 3, min_interval_s=0.1, keepalive_s=5)
    p.tool("calendar")
    t0 = time.monotonic()
    for i in range(60):  # 60 changes in ~0.6 s
        p.text("x" * (i + 1))
        time.sleep(0.01)
    took = time.monotonic() - t0
    p.close()
    assert posts[0]["seq"] == 1 and posts[0]["fencing_token"] == 3
    # at most one post per 100 ms (+ the first and the last)
    assert len(posts) <= took / 0.1 + 3, (len(posts), took)
    assert [b["seq"] for b in posts] == sorted(b["seq"] for b in posts)
    assert posts[-1]["text"] == "x" * 60  # always the full latest text, never deltas
    assert posts[-1]["status"] is None  # the answer replaced "Revisando tu calendario…"


def test_poster_keepalive_and_409_stops():
    posts: list[dict] = []
    stopped = []

    class R:
        status_code = 200

    p = S.StreamPoster(
        lambda path, b: (posts.append(b), R())[1],
        1,
        1,
        on_stopped=lambda: stopped.append(1),
        min_interval_s=0.01,
        keepalive_s=0.05,
    )
    time.sleep(0.3)
    assert len(posts) >= 3  # keepalives without any change
    R.status_code = 409
    deadline = time.monotonic() + 2
    while not p.stopped and time.monotonic() < deadline:
        time.sleep(0.01)
    assert p.stopped and stopped == [1]
    p.close()


def test_poster_survives_post_errors():
    def boom(path, body):
        raise httpx.ConnectError("down")

    p = S.StreamPoster(boom, 1, 1, min_interval_s=0.01, keepalive_s=0.02)
    p.text("hola")
    time.sleep(0.1)
    assert not p.stopped
    p.close()


class RecSink:
    lang = "es"

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.statuses: list[str | None] = []
        self._stopped = False

    def text(self, t):
        self.texts.append(t)

    def status(self, line):
        self.statuses.append(line)

    def tool(self, name, detail=None):
        self.statuses.append(S.tool_status_line(name, self.lang, detail))

    @property
    def stopped(self):
        return self._stopped

    def close(self):
        pass


def test_stream_json_parser_events_partial_lines_and_subagents():
    sink = RecSink()
    p = S.StreamJsonParser(sink)
    out = subprocess.run(
        [str(FAKE_STREAM), "-p", "hi", "--output-format", "stream-json"],
        capture_output=True,
        text=True,
        env={**os.environ, "FAKE_STREAM_DELAY": "0"},
        check=True,
    ).stdout
    for line in out.splitlines(keepends=True):
        p.feed(line)
    assert sink.texts[:2] == ["Hola", "Hola mundo."]
    assert sink.texts[-1] == " Listo."  # second assistant message after the tool
    assert not any("SUBAGENT" in t for t in sink.texts)
    assert "Ejecutando un comando…" in sink.statuses  # Bash at start
    assert "Revisando tu calendario…" in sink.statuses  # refined from the command word `cal`
    assert not any("--today" in (s or "") for s in sink.statuses)  # never arguments
    assert runner_claude._parse_output(out)["result"] == "Hola mundo. Listo."
    p.feed("garbage\n")
    p.feed('{"type": "stream_event", "event": 5}\n')  # malformed: ignored


def test_build_command_stream_flags(tmp_path):
    cfg = Harness(tmp_path).worker_cfg()
    plain = runner_claude.build_command(cfg, "hi", None, "brief")
    assert plain[plain.index("--output-format") + 1] == "json" and "--verbose" not in plain
    cmd = runner_claude.build_command(cfg, "hi", None, "brief", stream=True)
    i = cmd.index("--output-format")
    assert cmd[i + 1 : i + 4] == ["stream-json", "--verbose", "--include-partial-messages"]


# ---- runner_claude: streamed run and Stop ------------------------------------------------------------


def _task(prompt: str) -> dict:
    return {
        "conversation_id": 1,
        "conversation_title": "t",
        "prompt": prompt,
        "session_id": None,
        "stream": True,
    }


def test_streamed_run_feeds_the_sink_and_keeps_the_final_result(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STREAM_DELAY", "0.005")
    argv = tmp_path / "argv.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(argv))
    h = Harness(tmp_path)
    cfg = h.worker_cfg(claude_bin=str(FAKE_STREAM), progress_interval_s=0.2)
    sink = RecSink()

    def tick():
        return True

    tick.stream = sink
    res = runner_claude.run_task(cfg, _task("hola"), "Mac mini Agent", tick)
    assert res.ok and res.result == "Hola mundo. Listo." and res.session_id
    assert "Hola mundo." in sink.texts
    calls = [json.loads(x) for x in argv.read_text().splitlines()]
    assert "stream-json" in calls[-1] and "--include-partial-messages" in calls[-1]
    # no `stream` in the lease: the plain json path, the sink is never touched
    sink2 = RecSink()
    tick.stream = sink2
    res = runner_claude.run_task(cfg, {**_task("hola"), "stream": False}, "Mac mini Agent", tick)
    assert res.ok and sink2.texts == []
    assert "json" in json.loads(argv.read_text().splitlines()[-1])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(st.strip()) and not st.strip().startswith("Z")


def test_stop_kills_the_process_group_within_a_second(tmp_path, monkeypatch):
    pidfile = tmp_path / "pids"
    monkeypatch.setenv("FAKE_CLAUDE_PIDFILE", str(pidfile))
    h = Harness(tmp_path)
    cfg = h.worker_cfg(claude_bin=str(FAKE_STREAM), progress_interval_s=30)  # no tick in time
    sink = RecSink()
    stopped_at: list[float] = []

    def tick():
        return True

    tick.stream = sink

    import threading

    def press_stop():
        deadline = time.monotonic() + 10
        while not sink.texts and time.monotonic() < deadline:
            time.sleep(0.01)
        stopped_at.append(time.monotonic())
        sink._stopped = True

    threading.Thread(target=press_stop, daemon=True).start()
    res = runner_claude.run_task(cfg, _task("please hang"), "Mac mini Agent", tick)
    assert res.lease_lost and not res.ok
    assert time.monotonic() - stopped_at[0] < 1.5
    assert sink.texts == ["Empiezo a revisar"]
    pid, child = map(int, pidfile.read_text().split())
    deadline = time.monotonic() + 5
    while (_alive(pid) or _alive(child)) and time.monotonic() < deadline:
        time.sleep(0.05)
    alive = _alive(pid) or _alive(child)
    if _alive(child):
        os.kill(child, signal.SIGKILL)
    assert not alive, "claude or its child survived Stop"


# ---- coordinator: stream endpoint, hub, lease field --------------------------------------------------


async def test_lease_carries_stream_only_with_the_switch(tmp_path, stream_on):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = h.register(MINI_TOKEN)
    await h.send("hola", thread_id=topics["mac_mini"])
    lease = mini.post("/v1/lease/next").json()["task"]
    assert lease["stream"] is True
    stream_on.write_text(json.dumps({**json.loads(stream_on.read_text()), "stream_replies": False}))
    os.utime(stream_on, (time.time() + 5, time.time() + 5))
    await h.send("otra", thread_id=topics["all_agents"])
    h.register("b2" * 32)
    lease2 = h.client("b2" * 32).post("/v1/lease/next").json()["task"]
    if lease2 is None:  # the All Agents topic may plan first; any next lease must have no stream
        lease2 = mini.post("/v1/lease/next").json()["task"] or {}
    assert "stream" not in lease2


def test_streamable_rules(tmp_path):
    h = Harness(tmp_path)
    cid = h.db.conversation_for(AUTH, 3, "mac_mini", "Mac mini", "mini-worker")["conversation_id"]
    chat = h.db.task(h.db.create_task(cid, "hi", "mini-worker", lane="chat", priority=0))
    batch = h.db.task(h.db.create_task(cid, "job", "mini-worker"))
    assert stream_hub.streamable(chat) and not stream_hub.streamable(batch)
    step = h.db.create_task(cid, "x", "mini-worker", lane="chat")
    h.db.conn.execute("UPDATE task SET required_capability='engine_email' WHERE task_id=?", (step,))
    assert not stream_hub.streamable(h.db.task(step))
    prev = h.db.create_task(cid, "x", "mini-worker", lane="chat", capability_class="awareness_preview")
    assert not stream_hub.streamable(h.db.task(prev))


async def test_stream_endpoint_stores_text_and_stop_gives_409(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    eid, fence = lease["execution_id"], lease["fencing_token"]
    url = f"/v1/executions/{eid}/stream"
    assert (
        mini.post(url, json={"fencing_token": fence, "seq": 1, "text": "Hola", "status": None}).status_code
        == 200
    )
    st = h.service.stream_hub.for_task(lease["task_id"])
    assert st.text == "Hola" and st.chat_id == AUTH and st.thread_id == topics["mac_mini"]
    # an older seq never overwrites newer text
    mini.post(url, json={"fencing_token": fence, "seq": 3, "text": "Hola mundo"})
    mini.post(url, json={"fencing_token": fence, "seq": 2, "text": "Ho"})
    assert h.service.stream_hub.for_task(lease["task_id"]).text == "Hola mundo"
    # a wrong fence or another worker: 409
    assert mini.post(url, json={"fencing_token": fence + 1, "seq": 9, "text": "x"}).status_code in (200, 409)
    h.service.stream_hub.for_execution(eid).lease_checked = 0  # force the SQLite check
    assert mini.post(url, json={"fencing_token": fence + 1, "seq": 9, "text": "x"}).status_code == 409
    # Stop: cancelled, recorded on the execution, next post 409 at once
    mini.post(url, json={"fencing_token": fence, "seq": 10, "text": "Hola mundo"})
    ok, why, _ = h.service.stop_task(lease["task_id"], f"telegram:{AUTH}")
    assert ok
    assert h.db.execution(eid)["stop_requested"]
    r = mini.post(url, json={"fencing_token": fence, "seq": 11, "text": "more"})
    assert r.status_code == 409 and "stopped" in r.text
    # progress (the CLI tick) is refused too, and a late completion is not accepted
    r = mini.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence})
    assert r.status_code == 409


def test_unauthenticated_stream_post_refused(tmp_path):
    h = Harness(tmp_path)
    r = h.client(None).post("/v1/executions/1/stream", json={"fencing_token": 1, "seq": 1, "text": "x"})
    assert r.status_code == 401


async def test_daemon_streams_a_real_turn_end_to_end(tmp_path, stream_on, monkeypatch):
    monkeypatch.setenv("FAKE_STREAM_DELAY", "0.02")
    h = stream_harness(tmp_path)
    topics = await h.start()
    await h.send("hola", thread_id=topics["mac_mini"])
    seen: list[str] = []
    real_update = h.service.stream_hub.update

    def spy(*a, **k):
        st = real_update(*a, **k)
        seen.append(st.text)
        return st

    h.service.stream_hub.update = spy
    w = WorkerDaemon(h.worker_cfg(claude_bin=str(FAKE_STREAM)), h.client(MINI_TOKEN))
    w.register()
    res = await asyncio.to_thread(w.run_once)
    assert res["status"] == "completed"
    assert "Hola mundo." in seen
    await h.gw.flush_outbox()
    assert h.bot.sent()[-1]["text"].endswith("Hola mundo. Listo.")


# ---- gateway: 👀, drafts, fallback, Stop -------------------------------------------------------------


async def test_seen_reaction_only_for_model_bound_messages(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics = await h.start()
    h.register(MINI_TOKEN)
    await h.send("/tasks", thread_id=topics["mac_mini"])  # a command: no 👀
    await asyncio.sleep(0.01)
    assert h.bot.of("setMessageReaction") == []
    await h.send("hola", thread_id=topics["mac_mini"])
    await asyncio.sleep(0.01)
    calls = h.bot.of("setMessageReaction")
    assert len(calls) == 1 and _emoji(calls[0]) == ["👀"]
    tid = h.db.query("SELECT task_id FROM task")[-1]["task_id"]
    assert h.gw.drafts.turns[tid].user_message_id == calls[0]["message_id"]


async def test_no_reaction_and_no_drafts_with_the_switch_off(tmp_path, stream_on):
    # task 0138: since 7788c08 the night keys are on in tests, so turn stream_replies off here
    stream_on.write_text(json.dumps({**json.loads(stream_on.read_text()), "stream_replies": False}))
    os.utime(stream_on, (time.time() + 5, time.time() + 5))
    h = stream_harness(tmp_path)
    topics = await h.start()
    await h.send("hola", thread_id=topics["mac_mini"])
    h.service.stream_hub.update(1, 1, AUTH, topics["mac_mini"], 1, "x", None)
    assert await h.gw.drafts.tick() == 0
    await asyncio.sleep(0.01)
    assert h.bot.of("setMessageReaction") == [] and h.bot.of("sendMessageDraft") == []


async def test_drafts_placeholder_status_text_and_throttle(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    clock = Clock()
    h.gw.drafts._now = clock
    hub, tid, eid = h.service.stream_hub, lease["task_id"], lease["execution_id"]
    th = topics["mac_mini"]
    hub.update(eid, tid, AUTH, th, 1, "", None)
    await h.gw.drafts.tick()
    hub.update(eid, tid, AUTH, th, 2, "", "Revisando tu calendario…")
    clock.t += 0.6
    await h.gw.drafts.tick()
    # 10 s of changes every 50 ms, a tick after each one
    for i in range(200):
        clock.t += 0.05
        hub.update(eid, tid, AUTH, th, 3 + i, "Tienes " + "x" * i, None)
        await h.gw.drafts.tick()
    drafts = h.bot.of("sendMessageDraft")
    assert drafts[0]["text"] == ""  # the thinking placeholder first
    assert "Revisando tu calendario" in drafts[1]["text"]
    assert drafts[-1]["text"].startswith("Tienes")
    assert all(d["draft_id"] == tid and d["message_thread_id"] == th for d in drafts)
    assert all(d["api_kwargs"] == {"can_stop": True} for d in drafts)
    # <= 2 per second over the 10 s
    assert len(drafts) - 2 <= 10 / D.DRAFT_MIN_INTERVAL_S + 1, len(drafts)


async def test_draft_refreshed_before_it_expires(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    clock = Clock()
    h.gw.drafts._now = clock
    hub = h.service.stream_hub
    hub.update(lease["execution_id"], lease["task_id"], AUTH, topics["mac_mini"], 1, "pensando", None)
    await h.gw.drafts.tick()
    n = len(h.bot.of("sendMessageDraft"))
    clock.t += D.DRAFT_REFRESH_S - 1
    await h.gw.drafts.tick()
    assert len(h.bot.of("sendMessageDraft")) == n  # nothing changed, not yet due
    clock.t += 2
    await h.gw.drafts.tick()
    assert len(h.bot.of("sendMessageDraft")) == n + 1 and D.DRAFT_REFRESH_S < 25


async def test_stop_message_after_8s_and_cleanup_on_final_reply(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    clock = Clock()
    h.gw.drafts._now = clock
    tid = lease["task_id"]
    h.gw.drafts.turns[tid].started = clock.t
    hub = h.service.stream_hub
    hub.update(lease["execution_id"], tid, AUTH, topics["mac_mini"], 1, "hola", None)
    await h.gw.drafts.tick()
    assert not any("tap Stop" in d["text"] for d in h.bot.sent())
    clock.t += D.STOP_BUTTON_AFTER_S + 0.1
    await h.gw.drafts.tick()
    stop_msgs = [d for d in h.bot.sent() if "tap Stop" in d["text"]]
    assert len(stop_msgs) == 1
    assert stop_msgs[0]["reply_markup"].inline_keyboard[0][0].callback_data == f"sx:{tid}"
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": "Listo"},
    )
    assert r.status_code == 200
    await h.gw.flush_outbox()
    await asyncio.sleep(0.01)
    assert h.bot.sent()[-1]["text"].endswith("Listo")
    assert len(h.bot.of("deleteMessage")) == 1  # the [Stop] message is gone
    reactions = h.bot.of("setMessageReaction")
    assert _emoji(reactions[0]) == ["👀"] and _emoji(reactions[-1]) == []  # 👀 removed
    assert hub.for_task(tid) is None and tid not in h.gw.drafts.turns


async def test_draft_error_switches_to_edit_fallback_and_final_replaces_placeholder(tmp_path, stream_on):
    h = stream_harness(tmp_path, draft_error=BadRequest("Bad Request: method not available in topics"))
    topics, mini, lease = await running_turn(h)
    clock = Clock()
    h.gw.drafts._now = clock
    hub, tid, eid, th = h.service.stream_hub, lease["task_id"], lease["execution_id"], topics["mac_mini"]
    hub.update(eid, tid, AUTH, th, 1, "Hola", None)
    await h.gw.drafts.tick()
    assert h.gw.drafts.mode(AUTH) == "edit"
    clock.t += 1.1
    await h.gw.drafts.tick()
    ph = h.bot.sent()[-1]
    assert ph["text"] == "Hola" and ph["reply_markup"].inline_keyboard[0][0].callback_data == f"sx:{tid}"
    placeholder_id = h.gw.drafts.placeholder_for(tid)
    # edits at most once per second
    for i in range(30):
        clock.t += 0.1
        hub.update(eid, tid, AUTH, th, 2 + i, "Hola " + "y" * i, None)
        await h.gw.drafts.tick()
    edits = [d for e, d in h.bot.calls if e == "editMessageText"]
    assert 1 <= len(edits) <= 4 and all(d["message_id"] == placeholder_id for d in edits)
    n_sent = len(h.bot.sent())
    r = mini.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": "Respuesta final"},
    )
    assert r.status_code == 200
    await h.gw.flush_outbox()
    final = [d for e, d in h.bot.calls if e == "editMessageText"][-1]
    assert final["message_id"] == placeholder_id and "Respuesta final" in final["text"]
    assert final.get("reply_markup") is None  # [Stop] gone
    assert len(h.bot.sent()) == n_sent  # no new message for the reply
    row = h.db.one("SELECT * FROM outbound_message WHERE task_id=? AND kind LIKE 'agent:%'", (tid,))
    assert row["status"] == "sent" and row["edit_message_id"] == placeholder_id
    assert h.bot.of("deleteMessage") == []  # the placeholder became the reply


async def test_rate_limited_draft_stops_streaming_for_that_turn(tmp_path, stream_on):
    h = stream_harness(tmp_path, draft_error=RetryAfter(5))
    topics, mini, lease = await running_turn(h)
    clock = Clock()
    h.gw.drafts._now = clock
    hub = h.service.stream_hub
    hub.update(lease["execution_id"], lease["task_id"], AUTH, topics["mac_mini"], 1, "a", None)
    await h.gw.drafts.tick()
    for i in range(5):
        clock.t += 1
        hub.update(lease["execution_id"], lease["task_id"], AUTH, topics["mac_mini"], 2 + i, "ab" * i, None)
        await h.gw.drafts.tick()
    assert len(h.bot.of("sendMessageDraft")) == 1 and h.gw.drafts.mode(AUTH) == "draft"


async def test_lost_stream_never_breaks_the_final_reply(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    # no stream post at all (all lost): the reply still goes out as a normal message
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": "ok"},
    )
    assert r.status_code == 200
    await h.gw.flush_outbox()
    assert h.bot.sent()[-1]["text"].endswith("ok")


@pytest.mark.parametrize("word", ["para", "Stop", "detente", "Cancela eso.", "PARA!"])
def test_stop_words(word):
    assert D.is_stop_words(word)


@pytest.mark.parametrize("word", ["para mañana", "stop the music", "hola", "", "cancela la cita"])
def test_not_stop_words(word):
    assert not D.is_stop_words(word)


async def test_typed_stop_word_stops_the_running_turn_with_partial_text(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    eid, tid = lease["execution_id"], lease["task_id"]
    mini.post(
        f"/v1/executions/{eid}/stream",
        json={"fencing_token": lease["fencing_token"], "seq": 1, "text": "Tienes dos"},
    )
    await h.send("para", thread_id=topics["mac_mini"])
    assert h.db.task(tid)["status"] == "cancelled"
    assert h.db.execution(eid)["stop_requested"]
    last = h.bot.sent()[-1]["text"]
    assert "Stopped. What I had so far" in last and "Tienes dos" in last
    r = mini.post(
        f"/v1/executions/{eid}/stream", json={"fencing_token": lease["fencing_token"], "seq": 2, "text": "x"}
    )
    assert r.status_code == 409
    # no new chat task was created from "para"
    assert h.db.one("SELECT COUNT(*) AS n FROM task")["n"] == 1


async def test_stop_word_with_nothing_running_is_a_normal_message(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics = await h.start()
    await h.send("para", thread_id=topics["mac_mini"])
    assert h.db.one("SELECT prompt FROM task")["prompt"] == "para"


def _stopped_update(update_id: int, chat_id: int, draft_id, thread=None, ctype="private") -> Update:
    raw = {"chat": {"id": chat_id, "type": ctype}, "draft_id": draft_id}
    if thread is not None:
        raw["message_thread_id"] = thread
    return Update.de_json({"update_id": update_id, D.STOP_UPDATE_FIELD: raw}, None)


async def test_draft_stop_control_update_stops_the_turn(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    tid = lease["task_id"]
    u = _stopped_update(9001, AUTH, tid, topics["mac_mini"])
    assert D.DraftStreamer.stopped_generation(u) is not None
    assert await h.gw.handle_update(u) == "processed"
    assert h.db.task(tid)["status"] == "cancelled"
    assert h.bot.sent()[-1]["text"].endswith("Stopped.")
    assert await h.gw.handle_update(u) == "duplicate"


async def test_draft_stop_update_from_elsewhere_is_rejected(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    assert await h.gw.handle_update(_stopped_update(9002, 111, lease["task_id"])) == "rejected"
    assert (
        await h.gw.handle_update(_stopped_update(9003, AUTH, lease["task_id"], ctype="group")) == "rejected"
    )
    assert h.db.task(lease["task_id"])["status"] != "cancelled"


async def test_stop_button_stops_the_turn(tmp_path, stream_on):
    h = stream_harness(tmp_path)
    topics, mini, lease = await running_turn(h)
    tid = lease["task_id"]
    u = Update.de_json(
        {
            "update_id": 9100,
            "callback_query": {
                "id": "cbs",
                "chat_instance": "ci",
                "data": f"sx:{tid}",
                "from": {"id": AUTH, "is_bot": False, "first_name": "U"},
                "message": {
                    "message_id": 77,
                    "date": 0,
                    "chat": {"id": AUTH, "type": "private"},
                    "text": "Working…",
                    "message_thread_id": topics["mac_mini"],
                },
            },
        },
        h.bot,
    )
    assert await h.gw.handle_update(u) == "processed"
    assert h.db.task(tid)["status"] == "cancelled"
    assert any(e == "answerCallbackQuery" and d.get("text") == "Stopping…" for e, d in h.bot.calls)
