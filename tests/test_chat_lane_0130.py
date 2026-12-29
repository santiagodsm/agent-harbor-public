"""Task 0130 (WP1): chat lane, priority lease, long-poll wake, migration 0052.

Offline: temp SQLite, FastAPI TestClient, no Telegram, no Claude."""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
import time

import pytest
from fastapi.testclient import TestClient
from phase1_helpers import AUTH, MINI_TOKEN, Harness

from agent_harbor import lanes
from agent_harbor.awareness import switches as SW
from agent_harbor.coordinator.api import create_app
from agent_harbor.db import repository as R
from agent_harbor.db.repository import Database

CHAT_TOKEN = "c3" * 32  # test-only value, not a real token


def _conv(h: Harness, thread: int = 0) -> int:
    return h.db.conversation_for(AUTH, thread, "general", "General", None)["conversation_id"]


# ---- migration 0052 -------------------------------------------------------------------------------


def test_0052_columns_defaults_and_old_inserts(tmp_path):
    h = Harness(tmp_path)
    cols = {
        t: {r["name"] for r in h.db.query(f"PRAGMA table_info({t})")}
        for t in ("task", "conversation", "message", "execution", "outbound_message")
    }
    assert {"lane", "priority"} <= cols["task"]
    assert {"model_seen_message_id", "model_seen_outbound_id"} <= cols["conversation"]
    assert {"reply_to_telegram_id", "attachment_json"} <= cols["message"]
    assert "stop_requested" in cols["execution"]
    assert "edit_message_id" in cols["outbound_message"]
    cid = _conv(h)
    # code older than 0130 inserts without the new columns: defaults batch / 10
    now = h.db.now()
    h.db.conn.execute(
        "INSERT INTO task (conversation_id, kind, prompt, status, created_at, updated_at)"
        " VALUES (?, 'chat', 'old', 'queued', ?, ?)",
        (cid, now, now),
    )
    row = h.db.one("SELECT lane, priority FROM task WHERE prompt='old'")
    assert tuple(row) == ("batch", 10)
    with pytest.raises(sqlite3.IntegrityError):
        h.db.conn.execute(
            "INSERT INTO task (conversation_id, kind, prompt, status, created_at, updated_at, lane)"
            " VALUES (?, 'chat', 'x', 'queued', ?, ?, 'bogus')",
            (cid, now, now),
        )
    tid = h.db.create_task(cid, "hola", None, lane="chat", priority=0)
    assert tuple(h.db.one("SELECT lane, priority FROM task WHERE task_id=?", (tid,))) == ("chat", 0)
    with pytest.raises(ValueError):
        h.db.create_task(cid, "x", None, lane="fast")


def test_0052_backfills_timeline_cursors_on_a_schema_51_copy(tmp_path, monkeypatch):
    every = R.migration_files()
    monkeypatch.setattr(R, "migration_files", lambda: [m for m in every if m[0] <= 51])
    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    assert db.schema_version() == 51
    now = db.now()
    c = db.conn
    c.execute(
        "INSERT INTO conversation (chat_id, message_thread_id, title, created_at, updated_at)"
        " VALUES (?, 7, 'T', ?, ?)",
        (AUTH, now, now),
    )
    c.execute(
        "INSERT INTO conversation (chat_id, message_thread_id, title, created_at, updated_at)"
        " VALUES (?, 8, 'Empty', ?, ?)",
        (AUTH, now, now),
    )
    for i in range(3):
        c.execute(
            "INSERT INTO message (conversation_id, direction, author, text, created_at)"
            " VALUES (1,'in','user',?,?)",
            (f"m{i}", now),
        )
    c.execute(
        "INSERT INTO outbound_message (chat_id, message_thread_id, text, conversation_id, created_at)"
        " VALUES (?, 7, 'a', 1, ?)",
        (AUTH, now),
    )
    c.execute(  # posted in the topic without a conversation id (a Pilot note)
        "INSERT INTO outbound_message (chat_id, message_thread_id, text, created_at) VALUES (?, 7, 'b', ?)",
        (AUTH, now),
    )
    c.execute(  # another topic: not this conversation's
        "INSERT INTO outbound_message (chat_id, message_thread_id, text, created_at) VALUES (?, 9, 'c', ?)",
        (AUTH, now),
    )
    c.commit()
    monkeypatch.setattr(R, "migration_files", lambda: every)
    assert db.migrate()[0] == 52
    rows = db.query("SELECT model_seen_message_id, model_seen_outbound_id FROM conversation ORDER BY 1")
    got = sorted(
        tuple(r)
        for r in db.query(
            "SELECT conversation_id, model_seen_message_id, model_seen_outbound_id FROM conversation"
        )
    )
    assert got == [(1, 3, 2), (2, None, None)], rows
    assert db.query("PRAGMA foreign_key_check") == [] and db.one("PRAGMA integrity_check")[0] == "ok"


def test_0052_rollback_sql_runs(tmp_path):
    h = Harness(tmp_path)
    sql = next(s for v, _, s in R.migration_files() if v == 52)
    block = sql[sql.index("-- Rollback") : sql.index("-- End of rollback")].splitlines()
    stmt = "\n".join(line[7:] for line in block if line.startswith("--     "))
    h.db.conn.executescript(stmt)
    assert "lane" not in {r["name"] for r in h.db.query("PRAGMA table_info(task)")}
    assert 52 not in {r[0] for r in h.db.query("SELECT version FROM schema_migration")}
    assert h.db.one("PRAGMA integrity_check")[0] == "ok"


# ---- the lane -------------------------------------------------------------------------------------


@pytest.fixture
def sw(tmp_path):
    """Switches with chat_lane on (missing = on); a test may write {"chat_lane": false}."""
    p = tmp_path / "awareness.json"
    p.write_text("{}")
    p.chmod(0o600)
    SW.set_path(p)
    yield p
    SW.set_path(None)


def _app(h: Harness):
    return create_app(h.service, {MINI_TOKEN: "mini-worker", CHAT_TOKEN: "mini-chat"})


def _client(app, token) -> TestClient:
    return TestClient(app, headers={"Authorization": f"Bearer {token}"}, client=("127.0.0.1", 50000))


def _register(app, token) -> TestClient:
    c = _client(app, token)
    r = c.post("/v1/register", json={"protocol_version": 1, "hostname": "h", "claude_version": "2.1.311"})
    assert r.status_code == 200, r.text
    return c


def _lease(c, wait: float = 0) -> dict | None:
    r = c.post(f"/v1/lease/next?wait={wait:g}" if wait else "/v1/lease/next")
    assert r.status_code == 200, r.text
    return r.json()["task"]


def _batch(h, cid, n, target="mini-worker"):
    return [h.db.create_task(cid, f"batch {i}", target) for i in range(n)]


def _chat(h, cid, text="hola", target="mini-worker"):
    return h.db.create_task(cid, text, target, lane="chat", priority=0)


def _done(h, task_id):
    h.db.conn.execute("UPDATE task SET status='completed' WHERE task_id=?", (task_id,))


def test_lease_order_is_priority_then_age(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    mini = _register(app, MINI_TOKEN)
    cid = _conv(h)
    old = _batch(h, cid, 3)
    urgent = h.db.create_task(cid, "dev from chat", "mini-worker", priority=0)  # lane batch, priority 0
    assert _lease(mini)["task_id"] == urgent
    assert [_lease(mini)["task_id"] for _ in range(3)] == old


def test_chat_lane_leases_only_chat_and_batch_worker_waits_while_it_is_live(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    mini, chat = _register(app, MINI_TOKEN), _register(app, CHAT_TOKEN)
    cid = _conv(h)
    _batch(h, cid, 2)
    assert _lease(chat) is None  # batch work is never the lane's
    tid = _chat(h, _conv(h, 7))
    # the lane is live: the batch worker leaves the chat turn alone, takes its batch work
    got = _lease(mini)
    assert got["task_id"] != tid and got["kind"] == "chat"
    lease = _lease(chat)
    assert lease["task_id"] == tid and lease["agent_id"] == "mini-chat"
    assert lease["agent"]["agent_id"] == "mini-worker"  # Shelly's identity


def test_batch_worker_takes_chat_after_60_s_without_a_lane_heartbeat(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    mini, _chat_c = _register(app, MINI_TOKEN), _register(app, CHAT_TOKEN)
    tid = _chat(h, _conv(h))
    h.clock.advance(59)
    mini.post("/v1/heartbeat", json={})
    assert _lease(mini) is None
    h.clock.advance(2)  # 61 s since the lane's last heartbeat
    assert _lease(mini)["task_id"] == tid


def test_batch_worker_takes_chat_when_the_lane_is_absent_held_or_switched_off(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    mini = _register(app, MINI_TOKEN)
    a = _chat(h, _conv(h, 1))
    assert _lease(mini)["task_id"] == a  # never installed: today's behaviour
    chat = _register(app, CHAT_TOKEN)
    b = _chat(h, _conv(h, 2))
    assert _lease(mini) is None
    r = chat.post("/v1/lease/next?hold=memory")
    assert r.status_code == 200 and r.json()["task"] is None and r.json()["held_until"]
    assert _lease(mini)["task_id"] == b  # held: the batch worker serves chat
    c = _chat(h, _conv(h, 3))
    assert _lease(chat)["task_id"] == c  # asking again ends the hold
    d = _chat(h, _conv(h, 4))
    assert _lease(mini) is None
    sw.write_text(json.dumps({"chat_lane": False}))
    assert _lease(mini)["task_id"] == d
    assert mini.post("/v1/lease/next?hold=memory").status_code == 422  # only a lane holds


def test_one_running_chat_turn_per_conversation(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    chat = _register(app, CHAT_TOKEN)
    cid = _conv(h)
    first, second = _chat(h, cid, "uno"), _chat(h, cid, "dos")
    assert _lease(chat)["task_id"] == first
    assert _lease(chat) is None  # same Claude session: waits for the first
    _done(h, first)
    assert _lease(chat)["task_id"] == second


def test_lane_records_and_resumes_shellys_session(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    mini, chat = _register(app, MINI_TOKEN), _register(app, CHAT_TOKEN)
    cid = _conv(h)
    _chat(h, cid)
    lease = _lease(chat)
    r = chat.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={
            "fencing_token": lease["fencing_token"],
            "status": "completed",
            "result": "ok",
            "session_id": "S1",
        },
    )
    assert r.status_code == 200, r.text
    assert h.db.active_session(cid, "mini-worker")["session_id"] == "S1"
    assert h.db.active_session(cid, "mini-chat") is None
    _chat(h, cid, "otra")
    h.clock.advance(120)  # the lane goes stale: the batch worker resumes the same session
    assert _lease(mini)["session_id"] == "S1"


def test_submit_chat_sets_lane_and_priority(tmp_path, sw):
    import asyncio

    h = Harness(tmp_path)
    asyncio.run(h.send("hola"))
    t = h.db.one("SELECT lane, priority FROM task ORDER BY task_id DESC LIMIT 1")
    assert tuple(t) == ("chat", 0)
    sw.write_text(json.dumps({"chat_lane": False}))
    asyncio.run(h.send("otra"))
    t = h.db.one("SELECT lane, priority FROM task ORDER BY task_id DESC LIMIT 1")
    assert tuple(t) == ("batch", 0)  # switch off: the batch worker, still first
    assert lanes.submit_fields("dev") == ("batch", 0)


def _poll_in_thread(c, wait, out):
    def run():
        t0 = time.monotonic()
        out["task"] = _lease(c, wait)
        out["t"] = time.monotonic()
        out["took"] = out["t"] - t0

    th = threading.Thread(target=run)
    th.start()
    return th


def _wait_for_waiter(h, lane="chat"):
    for _ in range(500):
        if h.service.waker.waiting(lane):
            return
        time.sleep(0.005)
    raise AssertionError("the long-poll never registered")


def test_long_poll_wakes_within_100_ms_and_times_out_empty(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    chat = _register(app, CHAT_TOKEN)
    cid = _conv(h)
    with chat:
        out: dict = {}
        th = _poll_in_thread(chat, 5, out)
        _wait_for_waiter(h)
        time.sleep(0.2)  # really waiting
        t0 = time.monotonic()
        tid = _chat(h, cid)
        th.join(5)
        assert out["task"]["task_id"] == tid
        assert out["t"] - t0 < 0.1, out["t"] - t0
        # nothing queued: returns empty after `wait`, not before
        out2: dict = {}
        th = _poll_in_thread(chat, 0.3, out2)
        th.join(5)
        assert out2["task"] is None and 0.25 <= out2["took"] < 2.0
    assert h.service.waker.waiting("chat") == 0  # unregistered


def test_wake_happens_after_commit_not_before(tmp_path, sw):
    h = Harness(tmp_path)
    seen = []
    h.db.task_listeners.append(lambda lane: seen.append((lane, h.db._depth)))
    cid = _conv(h)
    with h.db.tx():
        _chat(h, cid)
        assert seen == []  # still inside the transaction
    assert seen == [("chat", 0)]
    with pytest.raises(RuntimeError):
        with h.db.tx():
            _chat(h, cid)
            raise RuntimeError("rolled back")
    assert seen == [("chat", 0)]  # a rolled-back task wakes nobody


def test_acceptance_chat_queue_wait_p95_under_half_a_second_with_50_batch_tasks(tmp_path, sw):
    """Handoff section 3, WP1: 50 queued batch tasks; each chat turn is leased by the lane in
    < 0.5 s p95 (measured from the commit to the lease, through the long-poll)."""
    h = Harness(tmp_path)
    app = _app(h)
    mini, chat = _register(app, MINI_TOKEN), _register(app, CHAT_TOKEN)
    _batch(h, _conv(h), 50)
    waits = []
    with chat:
        for i in range(20):
            out: dict = {}
            th = _poll_in_thread(chat, 5, out)
            _wait_for_waiter(h)
            t0 = time.monotonic()
            tid = _chat(h, _conv(h, 100 + i), f"turn {i}")
            th.join(5)
            assert out["task"]["task_id"] == tid
            waits.append(out["t"] - t0)
            _done(h, tid)
    p95 = statistics.quantiles(waits, n=20)[18]
    assert p95 < 0.5, waits
    # the batch work is untouched and still FIFO for the batch worker
    assert h.db.one("SELECT COUNT(*) FROM task WHERE lane='batch' AND status='queued'")[0] == 50
    assert _lease(mini)["prompt"] == "batch 0"


def test_status_shows_the_chat_lane(tmp_path, sw):
    h = Harness(tmp_path)
    app = _app(h)
    assert any("chat lane (mini-chat): not installed" in x for x in h.service.chat_lane_lines())
    _register(app, CHAT_TOKEN)
    assert any("chat lane (mini-chat): online" in x for x in h.service.chat_lane_lines())
    h.clock.advance(61)
    assert any("not live since" in x for x in h.service.chat_lane_lines())


def test_engine_and_catalog_see_the_lane_as_shelly(tmp_path):
    from agent_harbor.engine.act import ENGINE_AGENTS
    from agent_harbor.worker import session as S
    from agent_harbor.worker.settings import WorkerConfig

    h = Harness(tmp_path)
    assert "mini-chat" in ENGINE_AGENTS
    assert h.service.engine_desk.caller_name("mini-chat") == h.service.engine_desk.caller_name("mini-worker")
    cfg = WorkerConfig(agent_name="shelly")
    assert S.agent_names(cfg, {"agent_id": "mini-chat"}) == ["shelly", "mini-worker", "mini-chat"]
    assert S.machine_of({"agent_id": "mini-chat"}, env={}) == "mini"


# ---- worker side ----------------------------------------------------------------------------------


def test_lane_settings_from_env(tmp_path):
    from agent_harbor.worker.settings import WorkerConfig

    cfg = WorkerConfig.from_env({"HARBOR_WORKER_LANE": "chat", "HARBOR_DEV_ENABLED": "1"})
    assert cfg.lane == "chat" and cfg.keychain_service == "agent-harbor-chat-token"
    assert cfg.journal_path.name == "journal-chat.sqlite" and not cfg.dev_enabled and not cfg.local.enabled
    assert cfg.lease_wait_s == 25.0
    cfg = WorkerConfig.from_env({"HARBOR_WORKER_LANE": "chat", "HARBOR_JOURNAL_PATH": str(tmp_path / "j")})
    assert cfg.journal_path == tmp_path / "j"
    assert WorkerConfig.from_env({}).lane == ""
    with pytest.raises(ValueError):
        WorkerConfig.from_env({"HARBOR_WORKER_LANE": "fast"})


def test_lane_token_keychain_then_secrets_env(tmp_path):
    from agent_harbor.worker import keychain as K

    sec = tmp_path / "secrets.env"
    sec.write_text("COORDINATOR_API_TOKEN_MINI_CHAT=" + CHAT_TOKEN + "\n")
    sec.chmod(0o600)

    def missing(_s):
        raise K.TokenUnavailable("no item")

    assert K.read_lane_token("agent-harbor-chat-token", sec, keychain=missing) == CHAT_TOKEN
    assert K.read_lane_token("agent-harbor-chat-token", sec, keychain=lambda _s: "kc") == "kc"
    with pytest.raises(K.TokenUnavailable):
        K.read_lane_token("agent-harbor-worker-token", sec, keychain=missing)  # never a fallback
    sec.chmod(0o644)
    with pytest.raises(K.TokenUnavailable):
        K.read_lane_token("agent-harbor-chat-token", sec, keychain=missing)  # loose file ignored
    assert "agent-harbor-chat-token" not in K.SECRETS_FALLBACK_KEYS  # no catalog tool gets it


class _Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


class _FakeClient:
    def __init__(self):
        self.calls = []

    def post(self, path, json=None, timeout=None):
        self.calls.append((path, timeout))
        if path.startswith("/v1/lease/next"):
            return _Resp({"task": None})
        return _Resp({"ok": True, "agent_id": "mini-chat", "results": []})


def test_lane_daemon_long_polls_or_holds_and_never_sleeps_after_a_long_poll(tmp_path, monkeypatch):
    from agent_harbor.worker.daemon import WorkerDaemon

    h = Harness(tmp_path)
    cfg = h.worker_cfg(lane="chat", lease_wait_s=25.0)
    client = _FakeClient()
    d = WorkerDaemon(cfg, client)
    d.replay_needed = False
    monkeypatch.setattr(d, "lane_memory_ok", lambda: (True, "ok"))
    assert d.run_once() is None
    assert client.calls[-1] == ("/v1/lease/next?wait=25", 35.0) and d._long_polled
    monkeypatch.setattr(d, "lane_memory_ok", lambda: (False, "memory pressure level 2"))
    assert d.run_once() is None
    assert client.calls[-1][0] == "/v1/lease/next?hold=memory" and not d._long_polled
    caps = d.capabilities()
    assert caps["lane"] == "chat" and "dev" not in caps and "onboard" not in caps
    # a batch worker is unchanged: plain poll
    b = WorkerDaemon(h.worker_cfg(), _FakeClient())
    b.replay_needed = False
    b.run_once()
    assert b.client.calls[-1] == ("/v1/lease/next", None)


def test_lane_memory_guard_numbers(tmp_path, monkeypatch):
    from agent_harbor.worker import local_runtime as LR
    from agent_harbor.worker.daemon import WorkerDaemon

    h = Harness(tmp_path)
    d = WorkerDaemon(h.worker_cfg(lane="chat"), _FakeClient())
    monkeypatch.setattr(LR, "read_memory", lambda: LR.MemoryInfo(16 * LR.GIB, 5 * LR.GIB, 1))
    assert d.lane_memory_ok()[0]
    monkeypatch.setattr(LR, "read_memory", lambda: LR.MemoryInfo(16 * LR.GIB, 3 * LR.GIB, 1))
    assert not d.lane_memory_ok()[0]
    monkeypatch.setattr(LR, "read_memory", lambda: LR.MemoryInfo(16 * LR.GIB, 9 * LR.GIB, 2))
    assert not d.lane_memory_ok()[0]

    def boom():
        raise OSError("sysctl")

    monkeypatch.setattr(LR, "read_memory", boom)
    assert d.lane_memory_ok() == (True, "unknown")


def test_every_claude_print_run_gets_stdin(tmp_path):
    """WP0 probe 3c: `claude -p` waits 3 s on an open, empty, non-TTY stdin. The runner gives
    every chat/dev/review/file run /dev/null (immediate EOF; measured 2026-11-15 on 2.1.325: no
    wait), and the triage/school runs pipe the prompt on stdin."""
    import inspect

    from agent_harbor.worker import runner_claude

    assert "stdin=subprocess.DEVNULL" in inspect.getsource(runner_claude._run)


# ---- plist, installer, maintenance helper ---------------------------------------------------------


def test_chat_plist_installer_and_maintenance_helper():
    import plistlib
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    f = root / "launchd" / "mini" / "com.agentharbor.chat.plist"
    assert subprocess.run(["/usr/bin/plutil", "-lint", str(f)], capture_output=True).returncode == 0
    p = plistlib.loads(f.read_bytes())
    assert p["ProgramArguments"][1:] == ["-m", "agent_harbor.cli", "worker", "--lane", "chat"]
    env = p["EnvironmentVariables"]
    w = plistlib.loads((root / "launchd" / "mini" / "com.agentharbor.worker.plist").read_bytes())
    for k in ("PATH", "HOME", "DISABLE_AUTOUPDATER", "TMPDIR", "HARBOR_COORDINATOR_URL", "HARBOR_CLAUDE_BIN"):
        assert env[k] == w["EnvironmentVariables"][k], k  # same Python, Claude and coordinator
    assert env["HARBOR_AGENT_NAME"] == "shelly" and env["HARBOR_MACHINE"] == "mini"
    assert not any(k.startswith(("HARBOR_DEV", "HARBOR_REVIEW", "HARBOR_LOCAL")) for k in env)
    assert p["StandardOutPath"].endswith("/logs/chat.log") and p["KeepAlive"] is True
    text = (root / "scripts" / "install-mini.sh").read_text()
    assert "LABELS=(coordinator worker chat tcc-watch backup files transcribe)" in text
    assert "CORE_LABELS=(coordinator worker tcc-watch backup)" in text  # chat loads only when named
    assert "chat) print harbor_chat ;;" in text and "COORDINATOR_API_TOKEN_MINI_CHAT" in text
    assert "ensure_files_token $SEC COORDINATOR_API_TOKEN_MINI_CHAT agent-harbor-chat-token chat" in text
    assert "harbor_chat" in (root / "ops" / "harbor-maintenance").read_text()
    from agent_harbor.config import WORKER_TOKEN_KEYS

    assert WORKER_TOKEN_KEYS["COORDINATOR_API_TOKEN_MINI_CHAT"] == "mini-chat"


def test_maintenance_helper_accepts_harbor_chat(tmp_path):
    import subprocess
    from pathlib import Path

    helper = Path(__file__).resolve().parents[1] / "ops" / "harbor-maintenance"
    env = {"HARBOR_MAINT_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}
    r = subprocess.run(
        ["/bin/zsh", str(helper), "start", "harbor_chat", "5", "test"], env=env, capture_output=True
    )
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "harbor_chat.until").exists()
