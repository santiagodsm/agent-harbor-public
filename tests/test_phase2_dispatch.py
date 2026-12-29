"""Phase 2: task states, unreachable workers and reconciliation, journal replay with exactly-once
completion, capability routing, and the /tasks /task /cancel /retry commands."""

from __future__ import annotations

import sqlite3

import httpx
import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness

from agent_harbor.db.repository import TASK_STATES, Database, migration_files
from agent_harbor.worker import runner_claude
from agent_harbor.worker.daemon import WorkerDaemon
from agent_harbor.worker.journal import Journal


def complete_body(lease, **kw):
    body = {
        "fencing_token": lease["fencing_token"],
        "status": "completed",
        "result": "done",
        "session_id": "s-1",
        "cost_usd": 0.01,
        "num_turns": 1,
        "claude_version": "2.1.310",
    }
    body.update(kw)
    return body


def mac_task(h: Harness, prompt="for the macbook", thread=5):
    h.db.save_topic(AUTH, "macbook", thread, "MacBook Pro", "macbook-worker")
    conv = h.db.conversation_for(AUTH, thread, "macbook", "MacBook Pro", "macbook-worker")
    return h.db.create_task(conv["conversation_id"], prompt, "macbook-worker"), conv


def go_silent(h: Harness, seconds: float | None = None):
    h.clock.advance(seconds if seconds is not None else h.cfg.heartbeat_timeout_s + 1)
    h.service.maintenance()


def agent_replies(h: Harness, task_id: int) -> list[str]:
    return [r["text"] for r in h.db.outbound() if r["task_id"] == task_id and r["kind"].startswith("agent:")]


# ---- schema ----------------------------------------------------------------------------------------


def test_task_states_match_architecture():
    assert TASK_STATES == (
        "draft",
        "queued",
        "assigned",
        "running",
        "waiting_for_dependency",
        "waiting_for_approval",
        "reconciling",
        "blocked",
        "failed",
        "cancelled",
        "completed",
    )


def test_migration_from_phase1_maps_states(tmp_path):
    path = tmp_path / "agent.sqlite"
    con = sqlite3.connect(path)
    for _version, _name, sql in migration_files()[:2]:
        con.executescript(sql)
    con.executescript(
        "CREATE TABLE schema_migration (version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
        " applied_at TEXT NOT NULL);"
        "INSERT INTO schema_migration VALUES (1,'0001_phase1.sql','x'),(2,'0002_outbox_claims.sql','x');"
        "INSERT INTO agent (agent_id, display_name, status)"
        " VALUES ('macbook-worker','MacBook Agent','offline');"
        "INSERT INTO conversation (chat_id, title, created_at, updated_at) VALUES (1,'t','x','x');"
        "INSERT INTO task (conversation_id, prompt, status, fence, created_at, updated_at)"
        " VALUES (1,'a','leased',1,'x','x'), (1,'b','completed',1,'x','x');"
        "INSERT INTO execution (task_id, agent_id, fencing_token, status, leased_at,"
        " lease_expires_at, ended_at)"
        " VALUES (2,'macbook-worker',1,'completed','x','y','z');"
    )
    con.close()
    db = Database(path)
    # everything after phase 1 (0001-0002) applies, in order; derived so new migrations don't break it
    assert db.migrate() == [v for v, _, _ in migration_files() if v >= 3]
    assert db.task(1)["status"] == "assigned" and db.task(2)["status"] == "completed"
    assert db.agent("macbook-worker")["status"] == "unreachable"
    assert db.one("SELECT idempotency_key FROM completion_receipt")[0] == "1:1"
    assert db.one("PRAGMA foreign_keys")[0] == 1
    assert db.query("PRAGMA foreign_key_check") == []
    assert db.project("agent-harbor-sandbox")["gateway_repo"] == "agent-harbor-sandbox"
    with pytest.raises(sqlite3.IntegrityError):  # the new CHECK holds
        db.conn.execute("UPDATE task SET status='leased' WHERE task_id=1")


# ---- unreachable and reconciling -------------------------------------------------------------------


def test_heartbeat_timeout_marks_unreachable_not_failed(tmp_path):
    h = Harness(tmp_path)
    tid, _ = mac_task(h)
    mac = h.register(MACBOOK_TOKEN)
    mac.post("/v1/lease/next")
    go_silent(h)
    assert h.db.agent("macbook-worker")["status"] == "unreachable"
    assert h.db.task(tid)["status"] != "failed"
    assert not [r for r in h.db.outbound() if "failed" in r["text"]]
    events = [r["operation"] for r in h.db.query("SELECT operation FROM audit_event")]
    assert "agent.unreachable" in events
    assert "unreachable" in h.service.status_text()
    mac.post("/v1/heartbeat", json={})  # back: online again
    assert h.db.agent("macbook-worker")["status"] == "online"


def test_running_task_enters_reconciling(tmp_path):
    h = Harness(tmp_path)
    tid, conv = mac_task(h)
    mac, mini = h.register(MACBOOK_TOKEN), h.register(MINI_TOKEN)
    lease = mac.post("/v1/lease/next").json()["task"]
    mac.post(f"/v1/executions/{lease['execution_id']}/progress", json={"fencing_token": 1})
    assert h.db.task(tid)["status"] == "running"
    before = len(h.db.outbound())
    go_silent(h)
    assert h.db.task(tid)["status"] == "reconciling"
    assert h.db.execution(lease["execution_id"])["status"] == "reconciling"
    # never re-run automatically: nobody can lease it, not even after the lease would expire
    mini.post("/v1/heartbeat", json={})
    assert mini.post("/v1/lease/next").json()["task"] is None
    go_silent(h, h.cfg.lease_seconds + 1)
    assert h.db.task(tid)["status"] == "reconciling" and len(h.db.executions_for_task(tid)) == 1
    # below the attention threshold nobody is bothered
    assert len(h.db.outbound()) == before
    # past it: told once, in the originating topic
    go_silent(h, h.cfg.reconcile_attention_s)
    go_silent(h, 60)
    told = [r for r in h.db.outbound()[before:] if "Needs you" in r["text"]]
    # task 0143: plain words, no task number; [Run again] [Drop] [Details] carry it
    assert len(told) == 1 and told[0]["message_thread_id"] == 5 and f"/retry {tid}" not in told[0]["text"]
    assert "(task" not in told[0]["text"] and "for the macbook" in told[0]["text"]
    assert f"tc:r:{tid}" in told[0]["reply_markup"] and f"tc:d:{tid}" in told[0]["reply_markup"]
    # 0143c: '/retry' alone acts on this topic's waiting task
    assert "Queued again" in h.service.retry_text("", "telegram:1", AUTH, 5)
    assert h.db.task(tid)["status"] == "queued"


def test_progress_after_reconnect_resumes(tmp_path):
    h = Harness(tmp_path)
    tid, _ = mac_task(h)
    mac = h.register(MACBOOK_TOKEN)
    lease = mac.post("/v1/lease/next").json()["task"]
    go_silent(h)
    assert h.db.task(tid)["status"] == "reconciling"
    r = mac.post(f"/v1/executions/{lease['execution_id']}/progress", json={"fencing_token": 1})
    assert r.status_code == 200 and r.json()["resumed"] is True
    assert h.db.task(tid)["status"] == "running"
    assert (
        mac.post(f"/v1/executions/{lease['execution_id']}/complete", json=complete_body(lease)).status_code
        == 200
    )
    assert h.db.task(tid)["status"] == "completed"


# ---- journal replay ----------------------------------------------------------------------------------


def replay(c, *entries):
    r = c.post("/v1/journal/replay", json={"entries": list(entries)})
    assert r.status_code == 200, r.text
    return [x["result"] for x in r.json()["results"]]


def finished_entry(lease, **kw):
    return {
        "execution_id": lease["execution_id"],
        "task_id": lease["task_id"],
        "fencing_token": lease["fencing_token"],
        "state": "finished",
        "outcome": complete_body(lease, **kw),
    }


def test_replay_required_before_new_lease(tmp_path):
    h = Harness(tmp_path)
    tid, conv = mac_task(h)
    h.db.create_task(conv["conversation_id"], "second", "macbook-worker")
    mac = h.register(MACBOOK_TOKEN)
    lease = mac.post("/v1/lease/next").json()["task"]
    go_silent(h)
    mac.post("/v1/heartbeat", json={})
    assert mac.post("/v1/lease/next").json() == {"task": None, "replay_required": True}
    assert replay(mac, finished_entry(lease)) == ["accepted"]
    assert mac.post("/v1/lease/next").json()["task"]["prompt"] == "second"


def test_journal_replay_completes_task_once(tmp_path):
    h = Harness(tmp_path)
    tid, _ = mac_task(h)
    mac = h.register(MACBOOK_TOKEN)
    lease = mac.post("/v1/lease/next").json()["task"]
    go_silent(h)  # the MacBook went away mid-task and finished offline
    mac.post("/v1/heartbeat", json={})
    assert replay(mac, finished_entry(lease, result="offline answer")) == ["accepted"]
    t = h.db.task(tid)
    assert t["status"] == "completed" and t["result"] == "offline answer"
    assert h.db.execution(lease["execution_id"])["accepted_via"] == "replay"
    assert agent_replies(h, tid) == ["🐙 Inky: offline answer"]


def test_duplicate_replay_ignored(tmp_path):
    h = Harness(tmp_path)
    tid, _ = mac_task(h)
    mac = h.register(MACBOOK_TOKEN)
    lease = mac.post("/v1/lease/next").json()["task"]
    assert (
        mac.post(f"/v1/executions/{lease['execution_id']}/complete", json=complete_body(lease)).status_code
        == 200
    )
    # the response was lost; the worker replays the same outcome, twice
    assert replay(mac, finished_entry(lease)) == ["duplicate"]
    assert replay(mac, finished_entry(lease, result="changed?")) == ["duplicate"]
    assert h.db.task(tid)["result"] == "done"
    assert len(agent_replies(h, tid)) == 1
    assert h.db.query("SELECT COUNT(*) FROM completion_receipt")[0][0] == 1
    # and a direct re-send of /complete is refused as a duplicate, with no effect
    r = mac.post(f"/v1/executions/{lease['execution_id']}/complete", json=complete_body(lease))
    assert r.status_code == 409 and "duplicate" in r.json()["detail"]
    assert len(agent_replies(h, tid)) == 1


def test_stale_fence_rejected_on_replay(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 7, "all_agents", "All Agents", None)
    tid = h.db.create_task(conv["conversation_id"], "anyone", None)
    mini, mac = h.register(MINI_TOKEN), h.register(MACBOOK_TOKEN)
    old = mac.post("/v1/lease/next").json()["task"]
    go_silent(h)
    assert h.db.retry_task(tid, actor=f"telegram:{AUTH}")[0]  # the owner: run it again
    mini.post("/v1/heartbeat", json={})
    new = mini.post("/v1/lease/next").json()["task"]
    assert new["fencing_token"] == old["fencing_token"] + 1
    mac.post("/v1/heartbeat", json={})
    assert replay(mac, finished_entry(old, result="stale")) == ["superseded"]
    assert h.db.execution(old["execution_id"])["status"] == "superseded"
    assert h.db.task(tid)["status"] == "assigned" and not agent_replies(h, tid)
    # a forged fence for the current execution is rejected as well
    forged = dict(finished_entry(new), fencing_token=new["fencing_token"] + 5)
    assert replay(mini, forged) == ["superseded"]
    # another worker's execution is not this worker's to report
    assert replay(mac, finished_entry(new)) == ["rejected"]
    assert h.db.task(tid)["status"] == "assigned"


def test_replay_unstarted_lease_requeues_and_interrupted_asks(tmp_path):
    h = Harness(tmp_path)
    t1, conv = mac_task(h, "never started")
    t2 = h.db.create_task(conv["conversation_id"], "interrupted", "macbook-worker")
    mac = h.register(MACBOOK_TOKEN)
    l1 = mac.post("/v1/lease/next").json()["task"]
    go_silent(h)
    mac.post("/v1/heartbeat", json={})
    assert replay(
        mac, {"execution_id": l1["execution_id"], "task_id": t1, "fencing_token": 1, "state": "leased"}
    ) == ["requeued"]
    assert h.db.task(t1)["status"] == "queued"
    l1b = mac.post("/v1/lease/next").json()["task"]
    assert l1b["task_id"] == t1 and l1b["fencing_token"] == 2
    assert (
        mac.post(f"/v1/executions/{l1b['execution_id']}/complete", json=complete_body(l1b)).status_code == 200
    )
    l2 = mac.post("/v1/lease/next").json()["task"]
    assert l2["task_id"] == t2
    go_silent(h)
    mac.post("/v1/heartbeat", json={})
    entry = {
        "execution_id": l2["execution_id"],
        "task_id": t2,
        "fencing_token": 1,
        "state": "running",
        "pid": 4242,
        "pid_alive": False,
        "checkpoints": [{"name": "started"}],
    }
    # 0143c: an interrupted chat turn with no recorded side effect resumes by itself
    assert replay(mac, entry) == ["resumed"]
    t = h.db.task(t2)
    assert t["status"] == "queued" and t["needs_attention"] == 0
    assert not [r for r in h.db.outbound() if r["task_id"] == t2 and "needs you" in r["text"]]
    assert h.db.execution(l2["execution_id"])["status"] == "expired"
    l2b = mac.post("/v1/lease/next").json()["task"]
    assert l2b["task_id"] == t2 and l2b["fencing_token"] == 2
    assert l2b["resumed_after_restart"] == {"checkpoint": "started"}
    assert l2b["prompt"].startswith("[Agent Harbor note") and l2b["prompt"].endswith("interrupted")
    assert replay(mac, entry) == ["superseded"]  # a late copy of the old entry changes nothing
    # interrupted again: a run that keeps dying with a restart is not repeated a second time
    go_silent(h)
    mac.post("/v1/heartbeat", json={})
    entry2 = dict(entry, execution_id=l2b["execution_id"], fencing_token=2)
    assert replay(mac, entry2) == ["attention"]
    t = h.db.task(t2)
    assert t["status"] == "reconciling" and t["needs_attention"] == 1
    asks = [r for r in h.db.outbound() if r["task_id"] == t2 and "Needs you" in r["text"]]
    assert len(asks) == 1 and asks[0]["message_thread_id"] == 5 and "restarted it once" in asks[0]["text"]
    assert f"/retry {t2}" not in asks[0]["text"] and "(task" not in asks[0]["text"]
    assert replay(mac, entry2) == ["attention"]  # asked once only
    assert len([r for r in h.db.outbound() if r["task_id"] == t2 and "Needs you" in r["text"]]) == 1
    h.service.maintenance()
    assert len([r for r in h.db.outbound() if r["task_id"] == t2 and "Needs you" in r["text"]]) == 1


def test_replay_without_record_is_ambiguous(tmp_path):
    h = Harness(tmp_path)
    tid, _ = mac_task(h)
    mac = h.register(MACBOOK_TOKEN)
    mac.post("/v1/lease/next")
    go_silent(h)
    mac.post("/v1/heartbeat", json={})
    assert replay(mac) == []  # the journal was lost
    # 0143c: the worker is not running it (no journal entry) and nothing outside was recorded for
    # it: it resumes by itself, no question, and no replay_required loop
    assert h.db.task(tid)["needs_attention"] == 0 and h.db.task(tid)["status"] == "queued"
    assert not [r for r in h.db.outbound() if r["task_id"] == tid and "needs you" in r["text"]]
    again = mac.post("/v1/lease/next").json()["task"]
    assert again["task_id"] == tid and again["fencing_token"] == 2


# ---- the worker daemon side of the journal ----------------------------------------------------------


class Flaky:
    """Wraps a client: while `down`, every request raises ConnectError (Tailscale stopped)."""

    def __init__(self, client):
        self.client, self.down, self.paths = client, False, []
        self.fail_paths: set[str] = set()

    def post(self, path, json=None):
        self.paths.append(path)
        if self.down or any(path.endswith(p) for p in self.fail_paths):
            raise httpx.ConnectError("offline", request=httpx.Request("POST", path))
        return self.client.post(path, json=json)


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
    monkeypatch.delenv("FAKE_CLAUDE_VERSION", raising=False)


def test_worker_finishes_offline_and_replays_once(tmp_path, fake_env):
    h = Harness(tmp_path)
    tid, _ = mac_task(h, "unplug me")
    flaky = Flaky(h.client(MACBOOK_TOKEN))
    d = WorkerDaemon(h.worker_cfg(), flaky)
    d.register()

    def run_task(cfg, task, label, tick):
        flaky.down = True  # Tailscale stops mid-task
        assert tick() is True  # progress fails: transient, keep going
        return runner_claude.run_task(cfg, task, label, lambda: True)

    d.run_task = run_task
    with pytest.raises(httpx.ConnectError):
        d.run_once()  # the completion cannot be sent
    entry = d.journal.entry(1)
    assert entry["state"] == "finished" and "fake answer to: unplug me" in entry["outcome"]
    assert entry["pid"] is None or entry["pid"] > 0
    go_silent(h)
    assert h.db.task(tid)["status"] == "reconciling"
    assert not agent_replies(h, tid)
    flaky.down = False  # Tailscale back
    d.heartbeat_if_due()
    assert d.run_once() is None  # replays first, then nothing else to lease
    assert flaky.paths[-2:] == ["/v1/journal/replay", "/v1/lease/next"]
    assert h.db.task(tid)["status"] == "completed"
    assert agent_replies(h, tid) == ["🐙 Inky: fake answer to: unplug me"]
    assert d.journal.entry(1)["state"] == "reported" and d.journal.entry(1)["ack"] == "accepted"
    # a restarted daemon over the same journal has nothing left to replay; no duplicate reply
    d2 = WorkerDaemon(h.worker_cfg(), h.client(MACBOOK_TOKEN))
    d2.register()
    assert d2.replay() == []
    assert len(agent_replies(h, tid)) == 1


def test_journal_records_lease_pid_checkpoints_before_reporting(tmp_path, fake_env):
    h = Harness(tmp_path)
    mac_task(h, "journal me")
    d = WorkerDaemon(h.worker_cfg(), h.client(MACBOOK_TOKEN))
    d.register()
    seen = {}
    real_post = d._post

    def post(path, json=None):
        if path.endswith("/complete"):
            seen["entry"] = dict(d.journal.entry(1))  # what was on disk when the report left
        return real_post(path, json)

    d._post = post
    assert d.run_once()["status"] == "completed"
    e = seen["entry"]
    assert e["state"] == "finished" and e["pid"] and e["fencing_token"] == 1 and e["attempt"] == 1
    assert "fake answer to: journal me" in e["outcome"]
    assert [c["name"] for c in d.journal.checkpoints(1)][0] == "started"
    assert h.db.execution(1)["pid"] in (None, e["pid"])


def test_restarted_worker_reports_interrupted_run(tmp_path, fake_env):
    h = Harness(tmp_path)
    tid, _ = mac_task(h, "crash")
    cfg = h.worker_cfg()
    mac = h.register(MACBOOK_TOKEN)
    lease = mac.post("/v1/lease/next").json()["task"]
    j = Journal(cfg.journal_path)  # the old daemon got this far, then the Mac crashed
    j.record_lease(lease)
    j.mark_running(lease["execution_id"])
    j.set_pid(lease["execution_id"], 999_999)
    j.close()
    go_silent(h)
    d = WorkerDaemon(cfg, h.client(MACBOOK_TOKEN))
    d.register()
    d.run_once()  # replays first: the interrupted run resumes (0143c), then runs again here
    assert d.journal.entry(lease["execution_id"])["ack"] == "resumed"
    t = h.db.task(tid)
    assert t["needs_attention"] == 0 and t["status"] == "completed" and t["fence"] == 2


# ---- routing -----------------------------------------------------------------------------------------


def register(h, token, caps):
    c = h.client(token)
    assert c.post("/v1/register", json={"protocol_version": 1, "capabilities": caps}).status_code == 200
    return c


async def test_capability_based_routing(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mini = register(h, MINI_TOKEN, {"chat": True})
    mac = register(h, MACBOOK_TOKEN, {"chat": True, "dev": True})
    await h.send("anyone?", thread_id=topics["all_agents"])
    assert h.db.task(1)["target_agent"] == "mini-worker"  # chat: mini first
    await h.send("@macbook prefer the laptop", thread_id=topics["all_agents"])
    t2 = h.db.task(2)
    assert t2["target_agent"] == "macbook-worker" and t2["prompt"] == "prefer the laptop"
    await h.send("/dev agent-harbor-sandbox fix the readme", thread_id=topics["all_agents"])
    t3 = h.db.task(3)
    assert t3["kind"] == "dev" and t3["target_agent"] == "macbook-worker"  # only it can do dev
    assert t3["branch"] == "task/0003-fix-the-readme"
    # nobody online: queued for any worker with the capability
    h.clock.advance(h.cfg.heartbeat_timeout_s + 1)
    await h.send("/dev agent-harbor-sandbox add tests", thread_id=topics["all_agents"])
    t4 = h.db.task(4)
    assert t4["target_agent"] is None and "queued" in h.bot.sent()[-1]["text"]
    mini.post("/v1/heartbeat", json={})
    leased = []
    while (lease := mini.post("/v1/lease/next").json()["task"]) is not None:
        leased.append(lease["task_id"])
    assert 4 not in leased and 1 in leased  # the mini cannot do dev
    mac.post("/v1/heartbeat", json={})
    got = []
    while (lease := mac.post("/v1/lease/next").json()["task"]) is not None:
        got.append(lease["task_id"])
    # chat 2 waits: chat 1 of the same topic is still running on the mini (task 0130 WP1: one chat
    # turn per topic at a time)
    assert got == [3, 4] and h.db.task(2)["status"] == "queued"
    # a machine topic stays binding: queued for that machine while it is offline
    h.clock.advance(h.cfg.heartbeat_timeout_s + 1)
    await h.send("hi", thread_id=topics["macbook"])
    assert h.db.task(5)["target_agent"] == "macbook-worker"


def test_worker_advertises_dev_only_when_enabled(tmp_path):
    h = Harness(tmp_path)
    WorkerDaemon(h.worker_cfg(), h.client(MINI_TOKEN)).register()
    WorkerDaemon(h.worker_cfg(dev_enabled=True), h.client(MACBOOK_TOKEN)).register()
    assert not h.db.has_capability("mini-worker", "dev")
    assert h.db.has_capability("macbook-worker", "dev") and h.db.has_capability("mini-worker", "chat")


# ---- commands ----------------------------------------------------------------------------------------


async def test_tasks_task_cancel_retry_commands(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    mac = h.register(MACBOOK_TOKEN)
    await h.send("first job", thread_id=topics["macbook"])
    await h.send("second job", thread_id=topics["macbook"])
    lease = mac.post("/v1/lease/next").json()["task"]
    mac.post(f"/v1/executions/{lease['execution_id']}/progress", json={"fencing_token": 1})
    await h.send("/tasks", thread_id=topics["macbook"])
    text = h.bot.sent()[-1]["text"]
    # task 0021: plain words, no numbers for chat tasks; '/tasks all' is the old list
    # newest first (task 0021 review fix)
    assert text == "🐬 Pilot: Queued: 🐙 Inky, 'second job' (<1 min)\nRunning: 🐙 Inky, 'first job' (<1 min)"
    await h.send("/tasks all", thread_id=topics["macbook"])
    text = h.bot.sent()[-1]["text"]
    assert "0001 running" in text and "0002 queued" in text and "🐙 Inky" in text
    await h.send("/task 1", thread_id=topics["macbook"])
    short = h.bot.sent()[-1]["text"]
    assert short.startswith("🐬 Pilot (task 0001): running · 🐙 Inky") and "execution" not in short
    await h.send("/task 1 full", thread_id=topics["macbook"])
    detail = h.bot.sent()[-1]["text"]
    assert detail.startswith("🐬 Pilot (task 0001):") and "execution 1 on 🐙 Inky: running" in detail
    await h.send("/task nope", thread_id=topics["macbook"])
    assert "Usage: /task <n>" in h.bot.sent()[-1]["text"]
    # cancel a running task: the worker's next progress report is refused, its result ignored
    await h.send("/cancel 1", thread_id=topics["macbook"])
    assert "Cancelled (was running)" in h.bot.sent()[-1]["text"]
    assert h.db.task(1)["status"] == "cancelled"
    r = mac.post(f"/v1/executions/{lease['execution_id']}/progress", json={"fencing_token": 1})
    assert r.status_code == 409 and "cancelled" in r.text
    r = mac.post(f"/v1/executions/{lease['execution_id']}/complete", json=complete_body(lease))
    assert r.status_code == 409 and not agent_replies(h, 1)
    await h.send("/cancel 1", thread_id=topics["macbook"])
    assert "already cancelled" in h.bot.sent()[-1]["text"]
    await h.send("/cancel 2", thread_id=topics["macbook"])
    assert h.db.task(2)["status"] == "cancelled"
    await h.send("/cancel 99", thread_id=topics["macbook"])
    assert "no such task" in h.bot.sent()[-1]["text"]
    # retry only from reconciling/failed/blocked
    await h.send("third job", thread_id=topics["macbook"])
    l3 = mac.post("/v1/lease/next").json()["task"]
    await h.send("/retry 3", thread_id=topics["macbook"])
    assert "Not retried" in h.bot.sent()[-1]["text"]
    go_silent(h)
    await h.send("/retry 3", thread_id=topics["macbook"])
    assert "Queued again (was reconciling)" in h.bot.sent()[-1]["text"]
    mac.post("/v1/heartbeat", json={})
    assert replay(mac, finished_entry(l3, result="late")) == ["superseded"]
    l3b = mac.post("/v1/lease/next").json()["task"]
    assert l3b["task_id"] == 3 and l3b["fencing_token"] == 2
    await h.send("/help", thread_id=topics["macbook"])
    assert "/stop" in h.bot.sent()[-1]["text"] and "/cancel" not in h.bot.sent()[-1]["text"]


async def test_dev_refused_for_unregistered_project(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("/dev not-a-project do things", thread_id=topics["macbook"])
    text = h.bot.sent()[-1]["text"]
    assert "not registered; no task created" in text and "agent-harbor-sandbox" in text
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 0
    with pytest.raises(ValueError):
        h.db.create_task(1, "x", None, kind="dev", project="not-a-project")
    await h.send("/dev agent-harbor-sandbox", thread_id=topics["macbook"])
    assert "Usage: /dev" in h.bot.sent()[-1]["text"]
    # a chat message never becomes a dev task outside a project topic
    await h.send("please edit README and commit", thread_id=topics["macbook"])
    assert h.db.task(1)["kind"] == "chat"


async def test_project_topic_creates_dev_tasks(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    await h.send("/project nope")
    assert "Registered projects: agent-harbor, agent-harbor-sandbox" in h.bot.sent()[-1]["text"]
    await h.send("/project agent-harbor-sandbox")
    row = h.db.topic_by_key(AUTH, "project:agent-harbor-sandbox")
    assert row is not None and row["name"] == "Project: agent-harbor-sandbox"
    await h.send("/project agent-harbor-sandbox")  # idempotent
    assert len([e for e, _ in h.bot.calls if e == "createForumTopic"]) == 5
    await h.send("Add a CONTRIBUTING file", thread_id=row["message_thread_id"])
    t = h.db.task(1)
    assert t["kind"] == "dev" and t["project"] == "agent-harbor-sandbox"
    assert t["branch"] == "task/0001-add-a-contributing-file" and t["required_capability"] == "dev"
    # the same update replayed after a crash creates nothing new
    assert h.service.submit_chat(AUTH, row["message_thread_id"], "Add a CONTRIBUTING file", 5, 15) == 1
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 1


# ---- drills (not run against real machines here: only parsed, and their verdict logic checked) -----


async def test_cancel_and_retry_audit_the_authenticated_sender(tmp_path):
    """The audit actor of /cancel and /retry is the sender of the authenticated update, not a
    hard-coded id (review of 4714ce3)."""
    from agent_harbor.gateway.telegram_gateway import TelegramGateway

    other = 1234567
    h = Harness(tmp_path)
    h.gw = TelegramGateway(h.bot, h.service, other)
    await h.send("/start", user_id=other)
    topics = {r["topic_key"]: r["message_thread_id"] for r in h.db.topics(other)}
    await h.send("first job", thread_id=topics["macbook"], user_id=other)
    await h.send("/cancel 1", thread_id=topics["macbook"], user_id=other)
    await h.send("second job", thread_id=topics["macbook"], user_id=other)
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=2")
    await h.send("/retry 2", thread_id=topics["macbook"], user_id=other)
    rows = h.db.query(
        "SELECT operation, actor FROM audit_event WHERE operation IN ('task.cancel','task.retry') ORDER BY id"
    )
    who = f"telegram:{other}"
    assert [tuple(r) for r in rows] == [("task.cancel", who), ("task.retry", who)]
    for bad in ("telegram:1000000001x", "coordinator", "", "telegram:"):
        with pytest.raises(ValueError):
            h.db.cancel_task(2, actor=bad)
