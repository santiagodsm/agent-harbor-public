"""Regression tests for the Phase 1 review (2026-10-25), findings 2 and 4-9.

Ported from the reviewer's repros in p1review/ (race.py: concurrent outbox flushes sent a reply
twice; cmd.json: the Claude command line lacked --restricted). Each test fails on the pre-fix code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from phase1_helpers import AUTH, MINI_TOKEN, STRANGER, Harness, msg_update
from telegram.error import NetworkError

from agent_harbor.audit_sampler import AuditSampler
from agent_harbor.config import ConfigError
from agent_harbor.gateway.telegram_gateway import parse_history_arg
from agent_harbor.redact import RedactingFormatter
from agent_harbor.worker import runner_claude
from agent_harbor.worker.daemon import WorkerDaemon
from agent_harbor.worker.tailscale_guard import CoordinatorPathUntrusted, TailscaleGuard

# ---- finding 2: outbox double send ------------------------------------------------------------


class SlowBot:
    """Ported from p1review/race.py: send_message yields to the loop before returning."""

    def __init__(self, fail_on: set[int] | None = None):
        self.sent: list[str] = []
        self.n = 0
        self.fail_on = fail_on or set()

    async def send_message(self, chat_id, text, message_thread_id=None, **kwargs):
        await asyncio.sleep(0.05)
        call = len(self.sent) + 1
        if call in self.fail_on:
            self.fail_on.discard(call)
            raise NetworkError("boom")
        self.n += 1
        self.sent.append(text)
        return SimpleNamespace(message_id=self.n)


async def test_concurrent_flushes_send_once(tmp_path):
    h = Harness(tmp_path)
    bot = SlowBot()
    h.gw.bot = bot
    h.service.reply(AUTH, None, "hello")
    await asyncio.gather(h.gw.flush_outbox(), h.gw.flush_outbox(), h.gw.flush_outbox())
    assert bot.sent == ["hello"]
    assert [r["status"] for r in h.db.outbound()] == ["sent"]


async def test_two_gateway_instances_on_one_db_send_once(tmp_path):
    """The claim lives in SQLite, so even two gateway objects (no shared lock) cannot both send."""
    h = Harness(tmp_path)
    bot = SlowBot()
    h.gw.bot = bot
    from agent_harbor.gateway.telegram_gateway import TelegramGateway

    gw2 = TelegramGateway(bot, h.service, AUTH)
    h.service.reply(AUTH, None, "only once")
    await asyncio.gather(h.gw.flush_outbox(), gw2.flush_outbox())
    assert bot.sent == ["only once"]


async def test_failed_chunk_resumes_without_resending_earlier_chunks(tmp_path):
    h = Harness(tmp_path)
    bot = SlowBot(fail_on={2})  # the second Bot API call (chunk 2) fails once
    h.gw.bot = bot
    text = "\n".join(["a" * 3000, "b" * 3000, "c" * 3000])
    conv = h.db.conversation_for(AUTH, None, None, "General", None)
    h.service.reply(AUTH, None, text, conv["conversation_id"])
    assert await h.gw.flush_outbox() == 0
    row = h.db.outbound()[0]
    assert row["status"] == "pending" and row["chunks_sent"] == 1
    assert await h.gw.flush_outbox() == 1
    assert [t[0] for t in bot.sent] == ["a", "b", "c"]  # chunk 1 was not sent twice
    assert h.db.outbound()[0]["status"] == "sent"
    assert h.db.message_count(conv["conversation_id"]) == 1


async def test_stale_claims_released_at_startup(tmp_path):
    h = Harness(tmp_path)
    h.service.reply(AUTH, None, "x")
    claim, rows = h.db.claim_outbound()
    assert len(rows) == 1
    h2 = h.reopen()
    assert h2.db.claim_outbound()[1] == []  # still claimed by the "dead" process
    assert h2.gw.reset_outbox_claims() == 1
    bot = SlowBot()
    h2.gw.bot = bot
    assert await h2.gw.flush_outbox() == 1 and bot.sent == ["x"]
    assert not h2.db.outbound_sent(rows[0]["id"], 5, claim=claim)  # the old claim is void


# ---- finding 5: lease loss stops Claude ---------------------------------------------------------


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
    monkeypatch.setenv("FAKE_CLAUDE_PIDFILE", str(tmp_path / "pids"))
    monkeypatch.delenv("FAKE_CLAUDE_VERSION", raising=False)
    return tmp_path


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie child of ours counts as dead
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(st.strip()) and not st.strip().startswith("Z")


def test_lease_lost_mid_run_kills_claude_process_group(tmp_path, fake_env):
    h = Harness(tmp_path)
    cfg = h.worker_cfg(progress_interval_s=0.3)
    task = {"conversation_id": 1, "conversation_title": "t", "prompt": "please hang", "session_id": None}
    pidfile = tmp_path / "pids"
    ticks = []

    def tick():
        ticks.append(1)
        return not pidfile.exists()  # lost as soon as claude is running

    t0 = time.monotonic()
    res = runner_claude.run_task(cfg, task, "Mac mini Agent", tick)
    assert res.lease_lost and not res.ok and "lease lost" in res.error
    assert time.monotonic() - t0 < 20
    pid, child = map(int, pidfile.read_text().split())
    deadline = time.monotonic() + 5
    while (_alive(pid) or _alive(child)) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid) and not _alive(child), "claude or its child survived the lease loss"
    if _alive(child):
        os.kill(child, signal.SIGKILL)


def test_lease_lost_before_start_never_runs_claude(tmp_path, fake_env):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 3, "mac_mini", "Mac mini", "mini-worker")
    h.db.create_task(conv["conversation_id"], "hi", "mini-worker")
    ran = []

    def run_task(*a, **k):
        ran.append(1)

    d = WorkerDaemon(h.worker_cfg(), h.client(MINI_TOKEN), run_task=run_task)
    d.register()
    real_post = d._post

    def post(path, json=None):
        if path.endswith("/progress"):
            return httpx.Response(409, text="lease rejected", request=httpx.Request("POST", path))
        return real_post(path, json)

    d._post = post
    res = d.run_once()
    assert res["lease_lost"] and not ran
    assert h.db.execution(1)["status"] != "completed"


def test_lease_lost_mid_run_reports_nothing(tmp_path, fake_env):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 3, "mac_mini", "Mac mini", "mini-worker")
    h.db.create_task(conv["conversation_id"], "hi", "mini-worker")
    paths = []

    def run_task(cfg, task, label, tick):
        h.clock.advance(10_000)  # lease expires (task reconciling) and the owner retries it:
        h.db.expire_leases()  # the old fence is void, another worker could take it
        assert h.db.retry_task(1, actor=f"telegram:{AUTH}")[0]
        assert tick() is False
        return runner_claude.RunResult(
            False, None, "lease lost", None, None, None, None, None, lease_lost=True
        )

    d = WorkerDaemon(h.worker_cfg(), h.client(MINI_TOKEN), run_task=run_task)
    d.register()
    real_post = d._post
    d._post = lambda path, json=None: (paths.append(path), real_post(path, json))[1]
    assert d.run_once()["lease_lost"]
    assert not any(p.endswith("/complete") for p in paths)


# ---- finding 6: --add-dir only for approved project dirs (the sandbox itself was removed) ---------


def test_add_dir_only_for_approved(tmp_path):
    h = Harness(tmp_path)
    approved = tmp_path / "proj"
    approved.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "proj-link").symlink_to(approved)
    cfg = h.worker_cfg(approved_project_dirs=(str(approved),))
    dirs = runner_claude.approved_add_dirs(
        cfg, [str(other), str(tmp_path / "proj-link"), "/etc", str(approved), "relative"]
    )
    assert dirs == [str(approved.resolve())]
    cmd = runner_claude.build_command(cfg, "Use the Write tool", None, "brief", dirs)
    assert cmd[cmd.index("--add-dir") + 1] == str(approved.resolve()) and cmd.count("--add-dir") == 1
    assert runner_claude.approved_add_dirs(h.worker_cfg(), [str(approved)]) == []  # none in Phase 1


def test_worker_config_rejects_relative_approved_dirs():
    from agent_harbor.worker.settings import WorkerConfig

    with pytest.raises(ValueError):
        WorkerConfig.from_env({"HARBOR_APPROVED_PROJECT_DIRS": "rel/dir"})
    cfg = WorkerConfig.from_env({"HARBOR_APPROVED_PROJECT_DIRS": "/a:/b"})
    assert cfg.approved_project_dirs == ("/a", "/b")


# ---- finding 4: token only over the Tailscale tunnel ------------------------------------------

STATUS_OK = {
    "BackendState": "Running",
    "Peer": {
        "k1": {"DNSName": "phone.tail0000.ts.net.", "TailscaleIPs": ["100.64.0.11"], "Online": True},
        "k2": {
            "DNSName": "mac-mini.tail0000.ts.net.",
            "TailscaleIPs": ["100.64.0.10", "fd7a::1"],
            "Online": True,
        },
    },
}


def fake_runner(route_iface="utun2", status=STATUS_OK, ts_rc=0):
    calls = []

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "/sbin/route":
            out = f"   route to: 100.64.0.10\ndestination: 100.64.0.0\n  interface: {route_iface}\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        return subprocess.CompletedProcess(argv, ts_rc, json.dumps(status), "")

    return run, calls


def test_tailscale_guard_accepts_only_the_real_tunnel():
    run, calls = fake_runner()
    g = TailscaleGuard(run=run, cli="/x/tailscale")
    assert g.problem() is None
    assert calls[0] == ["/sbin/route", "-n", "get", "100.64.0.10"]
    assert calls[1] == ["/x/tailscale", "status", "--json"]
    assert "en0" in TailscaleGuard(run=fake_runner("en0")[0], cli="/x").problem()
    stopped = dict(STATUS_OK, BackendState="Stopped")
    assert "not running" in TailscaleGuard(run=fake_runner(status=stopped)[0], cli="/x").problem()
    offline = json.loads(json.dumps(STATUS_OK))
    offline["Peer"]["k2"]["Online"] = False
    assert "offline" in TailscaleGuard(run=fake_runner(status=offline)[0], cli="/x").problem()
    impostor = json.loads(json.dumps(STATUS_OK))
    impostor["Peer"]["k2"]["DNSName"] = "evil-box.tail0000.ts.net."
    assert "evil-box" in TailscaleGuard(run=fake_runner(status=impostor)[0], cli="/x").problem()
    gone = {"BackendState": "Running", "Peer": {}}
    assert "no Tailscale peer" in TailscaleGuard(run=fake_runner(status=gone)[0], cli="/x").problem()


def test_tailscale_guard_cli_missing_fails_closed(monkeypatch):
    import agent_harbor.worker.tailscale_guard as tg

    monkeypatch.setattr(tg, "TAILSCALE_CLIS", ("/nonexistent/tailscale",))
    g = tg.TailscaleGuard(run=fake_runner()[0])
    assert g.cli is None and g.problem() == "Tailscale CLI not found"


def test_guard_for_url():
    assert TailscaleGuard.for_url("http://127.0.0.1:8740") is None
    assert isinstance(TailscaleGuard.for_url("http://100.64.0.10:8740"), TailscaleGuard)
    for bad in ("http://100.99.1.1:8740", "http://example.com:8740", "http://10.0.0.5:8740"):
        with pytest.raises(ConfigError):
            TailscaleGuard.for_url(bad)


def test_worker_makes_no_request_when_path_is_not_tailscale(tmp_path):
    h = Harness(tmp_path)
    sent = []

    class Client:
        def post(self, *a, **k):
            sent.append(a)
            raise AssertionError("request made despite an untrusted path")

    guard = TailscaleGuard(run=fake_runner("en0")[0], cli="/x")
    d = WorkerDaemon(h.worker_cfg(), Client(), guard=guard)
    with pytest.raises(httpx.ConnectError) as e:
        d.register()
    assert isinstance(e.value, CoordinatorPathUntrusted) and not sent


    class StopAfterFirstWait(threading.Event):
        def wait(self, timeout=None):
            self.set()
            return True

    d.run_forever(StopAfterFirstWait())  # treated as "coordinator unreachable", not a crash
    assert not sent


# ---- finding 7: redaction covers tracebacks ---------------------------------------------------


def test_redaction_covers_exception_tracebacks():
    secret = "7" * 10 + ":" + "A" * 35
    other = "s3cr3t-worker-token-" + "x" * 30
    logger = logging.getLogger("redact-tb-test")
    logger.propagate = False
    out = []
    handler = logging.Handler()
    fmt = RedactingFormatter([other], "%(message)s")
    handler.emit = lambda rec: out.append(fmt.format(rec))
    logger.addHandler(handler)
    try:
        raise RuntimeError(f"POST https://api.telegram.org/bot{secret}/getUpdates failed, token {other}")
    except RuntimeError:
        logger.exception("send failed")
    logger.removeHandler(handler)
    text = "\n".join(out)
    assert "Traceback" in text and "RuntimeError" in text
    assert secret not in text and other not in text and "[REDACTED]" in text


# ---- finding 8: submit_chat atomic and idempotent ---------------------------------------------


async def test_submit_chat_is_idempotent_per_update(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    t1 = h.service.submit_chat(AUTH, topics["mac_mini"], "hi", 777, 9001)
    t2 = h.service.submit_chat(AUTH, topics["mac_mini"], "hi", 777, 9001)
    assert t1 == t2
    assert h.db.one("SELECT COUNT(*) FROM task WHERE source_update_id=777")[0] == 1
    assert h.db.one("SELECT COUNT(*) FROM message WHERE telegram_message_id=9001")[0] == 1
    assert sum(r["task_id"] == t1 for r in h.db.outbound()) == 1  # one acknowledgement


async def test_submit_chat_is_one_transaction(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    topics = await h.start()
    before = (h.db.one("SELECT COUNT(*) FROM message")[0], len(h.db.outbound()))

    def boom(*a, **k):
        raise RuntimeError("crash between message and task")

    monkeypatch.setattr(h.db, "create_task", boom)
    with pytest.raises(RuntimeError):
        h.service.submit_chat(AUTH, topics["mac_mini"], "hi", 778, 9002)
    assert (h.db.one("SELECT COUNT(*) FROM message")[0], len(h.db.outbound())) == before
    monkeypatch.undo()
    assert h.service.submit_chat(AUTH, topics["mac_mini"], "hi", 778, 9002) is not None


async def test_recovery_after_processing_but_before_finish_does_not_duplicate(tmp_path):
    h = Harness(tmp_path)
    topics = await h.start()
    assert await h.send("question", thread_id=topics["mac_mini"]) == "processed"
    uid = h._uid
    await h.send("/status", thread_id=topics["mac_mini"])
    # crash window: work committed, finish_update not yet written
    h.db.conn.execute(
        "UPDATE telegram_update SET status='received' WHERE update_id IN (?, ?)", (uid, uid + 1)
    )
    counts = (
        h.db.one("SELECT COUNT(*) FROM task")[0],
        h.db.one("SELECT COUNT(*) FROM message")[0],
        len(h.db.outbound()),
    )
    h2 = h.reopen()
    assert await h2.gw.recover() == 2
    assert (
        h2.db.one("SELECT COUNT(*) FROM task")[0],
        h2.db.one("SELECT COUNT(*) FROM message")[0],
        len(h2.db.outbound()),
    ) == counts
    assert h2.db.one("SELECT status FROM telegram_update WHERE update_id=?", (uid,))[0] == "processed"


# ---- finding 9: bounded audit for strangers / bad tokens; /history arguments ------------------


async def test_stranger_flood_is_sampled_and_payload_not_stored(tmp_path):
    h = Harness(tmp_path)
    for i in range(30):
        u = msg_update(h.bot, 5000 + i, f"spam {i}", user_id=STRANGER)
        assert await h.gw.handle_update(u) == "rejected"
    rows = h.db.query("SELECT * FROM audit_event WHERE result='rejected'")
    assert len(rows) == 5
    payloads = {r["payload"] for r in h.db.query("SELECT payload FROM telegram_update")}
    assert payloads == {"{}"}
    assert h.bot.sent() == []


def test_audit_sampler_windows_and_reports_suppressed():
    t = [0.0]
    s = AuditSampler(per_key=2, total=3, window_s=60, clock=lambda: t[0])
    assert [s.admit("a")[0] for _ in range(4)] == [True, True, False, False]
    assert s.admit("b") == (True, 0)
    assert s.admit("c")[0] is False  # total cap
    t[0] = 61
    assert s.admit("a") == (True, 2)  # two suppressed since its last write


def test_api_bad_token_flood_is_sampled(tmp_path):
    h = Harness(tmp_path)
    c = h.client("bad" * 20)
    for _ in range(40):
        assert c.post("/v1/lease/next").status_code == 401
    assert len(h.db.query("SELECT * FROM audit_event WHERE result='rejected'")) == 5


@pytest.mark.parametrize(
    "arg,expected",
    [("", 10), ("5", 5), ("0", 1), ("999999", 50), ("²", None), ("abc", None), ("-3", None), ("1e3", None),
     ("9" * 50, None)],
)
def test_parse_history_arg(arg, expected):
    assert parse_history_arg(arg) == expected


async def test_history_bad_args_answer_usage_not_failure(tmp_path):
    """/history was dropped in task 0021: any argument now gets the unknown-command line, never a
    failure and never a task."""
    h = Harness(tmp_path)
    topics = await h.start()
    for bad in ("/history ²", "/history abc", "/history " + "9" * 5000, "/history 3"):
        assert await h.send(bad, thread_id=topics["mac_mini"]) == "processed"
        assert "Unknown command /history" in h.bot.sent()[-1]["text"]
    assert h.db.query("SELECT COUNT(*) FROM task")[0][0] == 0
