"""Phase 1 worker: end to end with a fake `claude`, session resume, version pin, constraints."""

from __future__ import annotations

import json

import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness

from agent_harbor.worker import runner_claude
from agent_harbor.worker.daemon import WorkerDaemon


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    log = tmp_path / "claude-calls.jsonl"
    caf = tmp_path / "caffeinate.log"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(caf))
    monkeypatch.delenv("FAKE_CLAUDE_VERSION", raising=False)

    def calls():
        if not log.exists():
            return []
        return [json.loads(x) for x in log.read_text().splitlines()]

    return calls, caf


def worker(h: Harness, token: str, **kw) -> WorkerDaemon:
    d = WorkerDaemon(h.worker_cfg(**kw), h.client(token))
    d.register()
    return d


def prompt_calls(calls):
    return [c for c in calls() if "-p" in c["argv"]]


async def test_end_to_end_reply_in_originating_topic(tmp_path, fake_env):
    calls, caf = fake_env
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, MINI_TOKEN)
    await h.send("what is uptime?", thread_id=topics["mac_mini"])
    res = w.run_once()
    assert res["status"] == "completed"
    await h.gw.flush_outbox()
    last = h.bot.sent()[-1]
    assert last["message_thread_id"] == topics["mac_mini"]
    assert last["text"] == "🐢 Shelly: fake answer to: what is uptime?"
    ex = h.db.execution(1)
    assert ex["claude_version"] == "2.1.311" and ex["cost_usd"] > 0 and ex["num_turns"] == 1
    assert ex["session_id"]
    # caffeinate wrapped the claude process
    assert caf.read_text().split()[:2] == ["-i", "-w"]
    assert "fake answer to: what is uptime?" in h.service.history_text(AUTH, topics["mac_mini"])


def test_runner_passes_constraints_to_claude(tmp_path, fake_env):
    calls, _ = fake_env
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 3, "mac_mini", "Mac mini", "mini-worker")
    h.db.create_task(conv["conversation_id"], "--help me", "mini-worker")
    worker(h, MINI_TOKEN).run_once()
    (call,) = prompt_calls(calls)
    a = call["argv"]
    # v2 chat turn (task 0131): the prompt goes on stdin, never on the command line, so a leading
    # dash cannot become a flag; his message ends it (the fake puts stdin right after -p)
    assert a[0] == "-p" and call["stdin"] == a[1] and call["stdin"].rstrip().endswith("--help me")
    flags = {a[i]: a[i + 1] for i in range(2, len(a) - 1) if a[i].startswith("--")}
    assert flags["--output-format"] == "json" and flags["--model"] == "opus"
    assert not any(f.startswith("--max-") for f in flags)  # task 0143b: no turn or dollar limit
    # no sandbox since 2026-10-26: full access, audited, catalog-only MCP, no auto-update
    assert "--dangerously-skip-permissions" in a and "--strict-mcp-config" in a
    assert not any(x in a for x in ("--restricted", "--permission-mode", "--tools", "--allowedTools"))
    assert "PreToolUse" in json.loads(flags["--settings"])["hooks"]
    assert "--resume" not in a and call["env"]["DISABLE_AUTOUPDATER"] == "1"
    assert call["cwd"] == str(tmp_path / "workspaces" / str(conv["conversation_id"]))


async def test_session_resume_uses_stored_id(tmp_path, fake_env):
    calls, _ = fake_env
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, MINI_TOKEN)
    await h.send("one", thread_id=topics["mac_mini"])
    w.run_once()
    first_session = h.db.execution(1)["session_id"]
    h2 = h.reopen()  # coordinator restart between the two messages
    w2 = WorkerDaemon(h2.worker_cfg(), h2.client(MINI_TOKEN))
    w2.register()
    await h2.send("two", thread_id=topics["mac_mini"])
    w2.run_once()
    second = prompt_calls(calls)[-1]["argv"]
    assert second[second.index("--resume") + 1] == first_session
    assert h2.db.execution(2)["session_id"] == first_session
    assert prompt_calls(calls)[0]["cwd"] == prompt_calls(calls)[1]["cwd"]


async def test_topics_get_separate_sessions_and_directories(tmp_path, fake_env):
    calls, _ = fake_env
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, MINI_TOKEN)
    await h.send("same question", thread_id=topics["mac_mini"])
    await h.send("same question", thread_id=topics["all_agents"])
    w.run_once()
    w.run_once()
    a, b = prompt_calls(calls)
    assert a["cwd"] != b["cwd"] and "--resume" not in a["argv"] and "--resume" not in b["argv"]
    assert h.db.execution(1)["session_id"] != h.db.execution(2)["session_id"]


async def test_version_pin_enforced(tmp_path, fake_env, monkeypatch):
    calls, _ = fake_env
    monkeypatch.setenv("FAKE_CLAUDE_VERSION", "2.1.999")
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, MINI_TOKEN)
    await h.send("hello", thread_id=topics["mac_mini"])
    res = w.run_once()
    assert res["status"] == "failed"
    assert prompt_calls(calls) == []  # nothing was sent to Claude
    t = h.db.task(1)
    assert "2.1.999" in t["error"] and "pinned 2.1.311" in t["error"]
    await h.gw.flush_outbox()
    texts = {d["message_thread_id"]: d["text"] for d in h.bot.sent()}
    assert "Refusing to run" in texts[topics["mac_mini"]]
    assert "failed" in texts[topics["alerts"]]  # alert cross-posted


def test_lost_session_starts_fresh_and_retires_old(tmp_path, fake_env, monkeypatch):
    calls, _ = fake_env
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 3, "macbook", "MacBook Pro", "macbook-worker")
    cid = conv["conversation_id"]
    with h.db.tx() as c:
        h.db._store_session(c, cid, "macbook-worker", "gone-session", "opus")
    monkeypatch.setenv("FAKE_CLAUDE_FORGET", "gone-session")
    h.db.create_task(cid, "hi again", "macbook-worker")
    assert worker(h, MACBOOK_TOKEN).run_once()["status"] == "completed"
    new = h.db.active_session(cid, "macbook-worker")["session_id"]
    assert new != "gone-session"
    assert [s["status"] for s in h.db.sessions(cid)] == ["retired", "active"]


def test_claude_error_reported_as_failure(tmp_path, fake_env):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 3, "mac_mini", "Mac mini", "mini-worker")
    h.db.create_task(conv["conversation_id"], "please fail", "mini-worker")
    assert worker(h, MINI_TOKEN).run_once()["status"] == "failed"
    assert "error_during_execution" in h.db.task(1)["error"]


def test_child_env_drops_tokens(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("HARBOR_COORDINATOR_URL", "http://x")
    env = runner_claude._child_env()
    assert "TELEGRAM_BOT_TOKEN" not in env and "HARBOR_COORDINATOR_URL" not in env
