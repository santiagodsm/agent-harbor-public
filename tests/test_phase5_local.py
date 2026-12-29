"""Phase 5: bounded local tasks, model router, escalation, resource guards, /status and /usage.

Offline: fake claude, a fake local runtime (no model, no server), fake HTTP transports and fake
process launchers; the real coordinator API over TestClient and the recorded router config.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import timedelta

import httpx
import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness

from agent_harbor import local_tasks
from agent_harbor.coordinator.router import CLOUD, LOCAL, ModelRouter, eligible, load_config
from agent_harbor.db.repository import iso
from agent_harbor.worker import local_runtime as lr
from agent_harbor.worker.daemon import WorkerDaemon
from agent_harbor.worker.runner_claude import RunResult

GIB = lr.GIB


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
    for k in ("FAKE_CLAUDE_VERSION", "FAKE_PLAN", "FAKE_LOCAL_ANSWER", "FAKE_CLAUDE_TURNS"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path / "calls.jsonl"


def claude_calls(log) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(x)["argv"] for x in log.read_text().splitlines() if '"-p"' in x]


class FakeRuntime:
    """Stands in for LocalRuntime: no server, no model; answers and guard verdicts are scripted."""

    def __init__(self, models, answers=(), guard_ok=True, guard_reason="ok"):
        self.models = list(models)
        self.answers = list(answers)
        self.guard_ok, self.guard_reason = guard_ok, guard_reason
        self.chats, self.unloaded, self.stopped, self.reaped = [], [], 0, 0

    def available_models(self):
        return self.models

    def guard(self, model):
        return lr.GuardResult(self.guard_ok, self.guard_reason, {"available_gb": 40.0})

    def chat(self, model, messages, max_tokens=None):
        self.chats.append((model, messages))
        return lr.ChatResult(self.answers.pop(0), 120, 300, 40)

    def unload(self, model):
        self.unloaded.append(model)

    def reap_idle(self):
        self.reaped += 1
        return False

    def stop(self):
        self.stopped += 1


MLX_CFG = lr.LocalConfig(enabled=True, backend="mlx", models=lr.MLX_DEFAULT_MODELS)
OLLAMA_CFG = lr.LocalConfig(
    enabled=True, backend="ollama", models=lr.OLLAMA_DEFAULT_MODELS, max_params_b=8.0, reserve_gb=4.0
)
SMALL = "mlx-community/Qwen3-1.7B-4bit"
BIG = "mlx-community/Qwen3-30B-A3B-Instruct-2507-4bit"


def daemon(h: Harness, token: str, name: str, runtime=None, local_cfg=None) -> WorkerDaemon:
    state = h.tmp / f"w-{name}"
    cfg = h.worker_cfg(workspaces_root=state / "conversations", journal_path=state / "journal.sqlite")
    if local_cfg is not None:
        cfg = dataclasses.replace(cfg, local=local_cfg)
    d = WorkerDaemon(cfg, h.client(token), local_runtime=runtime)
    d.register()
    return d


def classify_cmd(text="Wi-Fi en1 lost connection") -> str:
    return f"/local classify disk, network, backup :: {text}"


def topic_texts(h, thread):
    return [o["text"] for o in h.db.outbound() if o["message_thread_id"] == thread]


# ---- router ------------------------------------------------------------------------------------

WORKERS_ALL = [
    {
        "agent_id": "macbook-worker",
        "online": True,
        "capabilities": {"local": True, "local_models": [SMALL, BIG]},
    },
    {
        "agent_id": "mini-worker",
        "online": True,
        "capabilities": {"local": True, "local_models": ["qwen3:8b"]},
    },
]


def test_router_only_selects_local_for_tested_classes():
    r = ModelRouter()
    cfg = r.config
    # the recorded benchmark: log summaries did not reach the threshold on any model
    assert r.tested_classes() == ["extract_json", "classify"]
    assert r.decide("local", "log_summary", WORKERS_ALL).route == CLOUD
    for cls in ("extract_json", "classify"):
        d = r.decide("local", cls, WORKERS_ALL)
        assert d.route == LOCAL and d.agent in ("macbook-worker", "mini-worker")
        model = next(m for m in cfg["models"] if m["id"] == d.model)
        assert eligible(cfg, model, cls)[0] and d.agent in model["agents"]
    # outside the tested classes: never local
    for kind in ("chat", "plan", "dev", "review"):
        for cls in (None, "classify"):
            assert r.decide(kind, cls, WORKERS_ALL).route == CLOUD
    assert r.decide("local", "translate", WORKERS_ALL).route == CLOUD


def test_router_needs_online_worker_with_model_and_matching_prompt_version():
    r = ModelRouter()
    offline = [dict(w, online=False) for w in WORKERS_ALL]
    assert r.decide("local", "classify", offline).route == CLOUD
    no_model = [dict(w, capabilities={"local": True, "local_models": []}) for w in WORKERS_ALL]
    assert r.decide("local", "classify", no_model).route == CLOUD
    disabled = [dict(w, capabilities={"local_models": [SMALL, "qwen3:8b"]}) for w in WORKERS_ALL]
    assert r.decide("local", "classify", disabled).route == CLOUD
    # a model is only routed to a worker it is recorded for (the 30B never goes to the mini)
    wrong_host = [
        {"agent_id": "mini-worker", "online": True, "capabilities": {"local": True, "local_models": [BIG]}}
    ]
    assert r.decide("local", "classify", wrong_host).route == CLOUD
    stale = load_config()
    for m in stale["models"]:
        m["prompt_version"] = local_tasks.PROMPT_VERSION - 1
    assert ModelRouter(stale).decide("local", "classify", WORKERS_ALL).route == CLOUD
    # mini alone: its benchmarked qwen3:8b serves the classes it passed
    mini_only = [WORKERS_ALL[1]]
    d = r.decide("local", "extract_json", mini_only)
    assert (d.route, d.model, d.agent) == (LOCAL, "qwen3:8b", "mini-worker")


def test_router_thresholds_are_checked_per_metric():
    cfg = {
        "never_local_kinds": ["chat", "plan", "dev", "review"],
        "thresholds": {
            "classify": {"min_cases": 20, "min_accuracy": 0.9, "min_precision": 0.95, "max_p95_s": 5}
        },
        "models": [
            {
                "id": "m",
                "agents": ["macbook-worker"],
                "prompt_version": local_tasks.PROMPT_VERSION,
                "benchmark": {"classify": {"n": 20, "accuracy": 0.9, "precision": 0.95, "p95_s": 5}},
            }
        ],
    }
    w = [
        {"agent_id": "macbook-worker", "online": True, "capabilities": {"local": True, "local_models": ["m"]}}
    ]
    assert ModelRouter(cfg).decide("local", "classify", w).route == LOCAL
    for key, bad in (("n", 19), ("accuracy", 0.89), ("precision", 0.94), ("p95_s", 5.1)):
        c = json.loads(json.dumps(cfg))
        c["models"][0]["benchmark"]["classify"][key] = bad
        assert ModelRouter(c).decide("local", "classify", w).route == CLOUD, key
    c = json.loads(json.dumps(cfg))
    del c["thresholds"]["classify"]
    assert ModelRouter(c).decide("local", "classify", w).route == CLOUD


def test_write_tasks_never_get_a_route(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, None, "general", "General", None)
    with pytest.raises(ValueError):
        h.db.create_task(conv["conversation_id"], "x", None, kind="chat", route="local", local_model=SMALL)
    with pytest.raises(ValueError):
        h.db.create_task(
            conv["conversation_id"], "{}", None, kind="local", capability_class="classify", route="local"
        )


# ---- validators ----------------------------------------------------------------------------------


def test_validators_check_format_and_grounding():
    log = "10:00 ok\n10:01 ERROR disk /dev/disk4 failed to mount\n"
    p = {"log": log}
    good = {
        "summary": "disk4 failed",
        "status": "failing",
        "errors": [{"line": "ERROR disk /dev/disk4 failed to mount", "what": "mount"}],
    }
    assert local_tasks.validate("log_summary", p, json.dumps(good)).ok
    assert local_tasks.validate("log_summary", p, "```json\n" + json.dumps(good) + "\n```").ok
    invented = dict(good, errors=[{"line": "ERROR disk /dev/disk9 exploded", "what": "x"}])
    assert not local_tasks.validate("log_summary", p, json.dumps(invented)).ok
    silent = dict(good, errors=[])
    assert "none were reported" in " ".join(
        local_tasks.validate("log_summary", p, json.dumps(silent)).reasons
    )
    assert not local_tasks.validate("log_summary", p, "Here is the summary: all fine").ok

    ep = local_tasks.parse_command("extract_json", "vendor, total :: Invoice from ACME, total $5.00")
    assert local_tasks.validate("extract_json", ep, '{"vendor": "ACME", "total": "$5.00"}').ok
    assert local_tasks.validate("extract_json", ep, '{"vendor": "ACME", "total": null}').ok
    assert not local_tasks.validate("extract_json", ep, '{"vendor": "ACME", "total": "$6.00"}').ok
    assert not local_tasks.validate("extract_json", ep, '{"vendor": "ACME"}').ok

    cp = local_tasks.parse_command("classify", "disk, network :: Wi-Fi down")
    assert local_tasks.validate("classify", cp, '{"label": "network"}').ok
    assert not local_tasks.validate("classify", cp, '{"label": "wifi"}').ok
    with pytest.raises(local_tasks.PayloadError):
        local_tasks.parse_command("classify", "only-one :: text")
    with pytest.raises(local_tasks.PayloadError):
        local_tasks.parse_command("extract_json", "no separator here")


# ---- guards and runtime ------------------------------------------------------------------------


def mem(avail_gb, pressure=1, total_gb=16):
    return lr.MemoryInfo(int(total_gb * GIB), int(avail_gb * GIB), pressure)


def test_guards_refuse_big_models_on_mini_and_low_memory():
    big_on_mini = dataclasses.replace(
        OLLAMA_CFG, models=(*lr.OLLAMA_DEFAULT_MODELS, lr.LocalModel("qwen3:14b", "ollama", 14.0, 9.3))
    )
    g = lr.check_guard(big_on_mini, "qwen3:14b", mem(14))
    assert not g.ok and "limit here 8B" in g.reason
    assert lr.check_guard(OLLAMA_CFG, "qwen3:8b", mem(10)).ok  # 5.92 GB + 4 GiB reserve fits in 10 GiB
    # measured loaded size (benchmark, num_ctx 4096): 5.92 GB + 4 GiB = 9.51 GiB needed
    assert [m.size_gb for m in lr.OLLAMA_DEFAULT_MODELS] == [5.92]
    assert lr.check_guard(OLLAMA_CFG, "qwen3:8b", mem(9.6)).ok  # the passing run started at 9.8 GiB
    tight = lr.check_guard(OLLAMA_CFG, "qwen3:8b", mem(9.4))
    assert not tight.ok and "needed 9.5 GiB" in tight.reason
    low = lr.check_guard(OLLAMA_CFG, "qwen3:8b", mem(8))  # the bench showed 8 GiB is not enough
    assert not low.ok and "available memory" in low.reason
    assert not lr.check_guard(OLLAMA_CFG, "qwen3:8b", mem(12, pressure=2)).ok
    assert not lr.check_guard(OLLAMA_CFG, "llama3.2", mem(12)).ok  # not allowlisted
    assert not lr.check_guard(lr.LocalConfig(), "qwen3:8b", mem(12)).ok  # disabled
    assert lr.check_guard(MLX_CFG, BIG, mem(40, total_gb=64)).ok
    assert not lr.check_guard(MLX_CFG, BIG, mem(20, total_gb=64)).ok  # 17.2 GB + 8 GiB reserve


def test_local_config_from_env_caps_the_mini():
    env = {"HARBOR_LOCAL_ENABLED": "1", "HARBOR_LOCAL_BACKEND": "ollama"}
    c = lr.LocalConfig.from_env(env)
    assert c.enabled and c.max_params_b == 8.0 and [m.id for m in c.models] == ["qwen3:8b"]
    with pytest.raises(ValueError):
        lr.LocalConfig.from_env({**env, "HARBOR_LOCAL_MAX_PARAMS_B": "14"})
    assert not lr.LocalConfig.from_env({}).enabled


class FakeProc:
    def __init__(self):
        self.pid = 999_999_999  # never a real process group: killpg raises and is ignored
        self.code = None

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.code = 0
        return 0


def test_mlx_server_started_on_loopback_offline_and_stopped_when_idle(tmp_path):
    seen, launched = [], []

    def handler(req: httpx.Request):
        seen.append((req.method, str(req.url)))
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        body = json.loads(req.content)
        assert body["temperature"] == 0.0 and body["chat_template_kwargs"] == {"enable_thinking": False}
        return httpx.Response(
            200, json={"choices": [{"message": {"content": '{"label": "disk"}'}}], "usage": {}}
        )

    def popen(cmd, **kw):
        launched.append((cmd, kw))
        return FakeProc()

    now = [1000.0]
    cfg = dataclasses.replace(MLX_CFG, log_path=tmp_path / "mlx.log", idle_s=60)
    rt = lr.LocalRuntime(
        cfg, http=httpx.Client(transport=httpx.MockTransport(handler)), clock=lambda: now[0], popen=popen
    )
    res = rt.chat(SMALL, [{"role": "user", "content": "x"}])
    assert res.text == '{"label": "disk"}'
    ((cmd, kw),) = launched
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1" and cmd[cmd.index("--model") + 1] == SMALL
    assert kw["env"]["HF_HUB_OFFLINE"] == "1" and kw["start_new_session"]
    assert all(u.startswith("http://127.0.0.1:") for _, u in seen)
    rt.chat(SMALL, [{"role": "user", "content": "y"}])
    assert len(launched) == 1  # reused while warm
    now[0] += 30
    assert not rt.reap_idle()
    now[0] += 31
    assert rt.reap_idle() and rt.proc is None


def test_ollama_short_keep_alive_and_explicit_unload():
    posts = []

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        posts.append((req.url.path, body))
        if req.url.path == "/api/chat":
            return httpx.Response(200, json={"message": {"content": '{"label": "x"}'}, "eval_count": 5})
        return httpx.Response(200, json={})

    rt = lr.LocalRuntime(OLLAMA_CFG, http=httpx.Client(transport=httpx.MockTransport(handler)), popen=None)
    rt.chat("qwen3:8b", [{"role": "user", "content": "x"}])
    rt.unload("qwen3:8b")
    (p1, chat), (p2, unload) = posts
    assert p1 == "/api/chat" and chat["keep_alive"] == "30s" and chat["think"] is False
    assert chat["options"]["num_ctx"] == 4096
    assert p2 == "/api/generate" and unload == {"model": "qwen3:8b", "keep_alive": 0}


# ---- end to end: route, validate, escalate -------------------------------------------------------


def test_local_success_records_model_route_and_validation(tmp_path, fake_env):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    rt = FakeRuntime([SMALL, BIG], answers=['{"label": "network"}'])
    mac = daemon(h, MACBOOK_TOKEN, "mac", rt, MLX_CFG)
    caps = h.db.capabilities("macbook-worker")
    assert caps["local"] and caps["local_models"] == [SMALL, BIG]
    asyncio.run(h.send(classify_cmd(), thread_id=threads["all_agents"]))
    t = h.db.task(1)
    assert (t["kind"], t["route"], t["local_model"], t["target_agent"]) == (
        "local",
        "local",
        SMALL,
        "macbook-worker",
    )
    assert mac.run_once()["status"] == "completed"
    (e,) = h.db.executions_for_task(1)
    assert (e["model"], e["route"], e["status"]) == (SMALL, "local", "completed")
    assert json.loads(e["validation"]) == {"ok": True, "reasons": []}
    assert json.loads(e["local_detail"])["guard"]["ok"] is True
    assert rt.unloaded == [SMALL] and not claude_calls(fake_env)
    texts = topic_texts(h, threads["all_agents"])
    # WP3: no "working…" ack; the route shows in the reply footer, no task number in chat
    assert not any("working" in x for x in texts)
    assert any(
        x.startswith("🐙 Inky: ") and '"label": "network"' in x and "local model " + SMALL in x
        and "output validated" in x and "0001" not in x
        for x in texts
    )


def test_validation_failure_escalates(tmp_path, fake_env, monkeypatch):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    rt = FakeRuntime([SMALL], answers=['{"label": "wifi"}'])  # not an allowed label
    mac = daemon(h, MACBOOK_TOKEN, "mac", rt, MLX_CFG)
    mini = daemon(h, MINI_TOKEN, "mini")  # no local models: takes the cloud attempt
    asyncio.run(h.send(classify_cmd(), thread_id=threads["all_agents"]))
    assert mac.run_once()["status"] == "failed"
    first = h.db.task(1)
    assert first["status"] == "failed"
    esc = h.db.task(2)
    assert (esc["kind"], esc["route"], esc["escalated_from"], esc["target_agent"]) == (
        "local",
        "cloud",
        1,
        None,
    )
    assert esc["prompt"] == first["prompt"]
    monkeypatch.setenv("FAKE_LOCAL_ANSWER", '{"label": "network"}')
    assert mini.run_once()["status"] == "completed"
    (argv,) = claude_calls(fake_env)
    assert '"enum": ["disk", "network", "backup"]' in argv[argv.index("--json-schema") + 1]
    (e1,), (e2,) = h.db.executions_for_task(1), h.db.executions_for_task(2)
    assert (e1["route"], e1["model"], e1["status"]) == ("local", SMALL, "failed")
    assert json.loads(e1["validation"])["ok"] is False
    assert "not one of the allowed labels" in e1["error"]
    assert (e2["route"], e2["model"], e2["status"]) == ("cloud", "opus", "completed")
    assert json.loads(e2["validation"])["ok"] is True
    texts = topic_texts(h, threads["all_agents"])
    assert any("Escalated to Claude." in x and "0002" not in x for x in texts)
    assert any(x.startswith("🐢 Shelly: ") and "after the local model failed" in x for x in texts)
    # a failed cloud attempt is not escalated again
    assert len(h.db.query("SELECT * FROM task")) == 2


def test_guard_refusal_escalates_without_loading(tmp_path, fake_env, monkeypatch):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    rt = FakeRuntime(["qwen3:8b"], guard_ok=False, guard_reason="available memory 3.0 GiB < needed 8.8 GiB")
    mini = daemon(h, MINI_TOKEN, "mini", rt, OLLAMA_CFG)
    asyncio.run(h.send(classify_cmd(), thread_id=threads["all_agents"]))
    assert h.db.task(1)["local_model"] == "qwen3:8b"
    assert mini.run_once()["status"] == "failed"
    assert rt.chats == []  # nothing was loaded
    assert "refused by guard" in h.db.executions_for_task(1)[0]["error"]
    monkeypatch.setenv("FAKE_LOCAL_ANSWER", '{"label": "network"}')
    assert mini.run_once()["status"] == "completed"
    assert h.db.task(2)["escalated_from"] == 1


def test_untested_class_goes_to_claude_directly(tmp_path, fake_env, monkeypatch):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    rt = FakeRuntime([SMALL, BIG])
    mac = daemon(h, MACBOOK_TOKEN, "mac", rt, MLX_CFG)
    asyncio.run(h.send("/local summarize 10:00 ERROR backup failed", thread_id=threads["all_agents"]))
    t = h.db.task(1)
    assert (t["route"], t["local_model"]) == ("cloud", None)
    monkeypatch.setenv(
        "FAKE_LOCAL_ANSWER",
        json.dumps(
            {
                "summary": "backup failed",
                "status": "failing",
                "errors": [{"line": "ERROR backup failed", "what": "x"}],
            }
        ),
    )
    assert mac.run_once()["status"] == "completed"
    assert rt.chats == [] and len(claude_calls(fake_env)) == 1
    assert h.db.task(1)["route"] == "cloud" and h.db.task(1)["route_reason"]  # reason via /task
    assert any("by Claude" in x for x in topic_texts(h, threads["all_agents"]))


def test_bad_local_command_creates_no_task(tmp_path):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    asyncio.run(h.send("/local translate hola", thread_id=threads["all_agents"]))
    asyncio.run(h.send("/local classify x :: only one label", thread_id=threads["all_agents"]))
    assert h.db.query("SELECT * FROM task") == []
    assert sum("Usage: /local" in x for x in topic_texts(h, threads["all_agents"])) == 2


def test_daemon_reaps_idle_server_and_stops_on_exit(tmp_path):
    import threading

    h = Harness(tmp_path)
    rt = FakeRuntime([SMALL])
    d = daemon(h, MACBOOK_TOKEN, "mac", rt, MLX_CFG)
    stop = threading.Event()
    d.run_once = lambda: stop.set()  # one loop iteration
    d.run_forever(stop)
    assert rt.reaped == 1 and rt.stopped == 1


# ---- diagnostics --------------------------------------------------------------------------------


def test_status_reports_versions_backup_queue_and_local_models(tmp_path):
    import asyncio

    h = Harness(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    for n in ("agent-harbor-20261024-0315.dmg", "agent-harbor-20261025-0315.tgz.enc",
              "agent-harbor-20261025-0315.sha256", "notes.txt"):
        (staging / n).write_text("x")
    h.service.cfg = dataclasses.replace(h.cfg, backup_staging=staging)
    daemon(h, MACBOOK_TOKEN, "mac", FakeRuntime([SMALL]), MLX_CFG)
    conv = h.db.conversation_for(AUTH, None, "general", "General", None)
    h.db.create_task(conv["conversation_id"], "q", None)
    text = h.service.status_text(asyncio.run(h.service.local.backup_status_line()))
    from agent_harbor.db.repository import migration_files

    assert f"schema v{len(migration_files())}" in text and "agent-harbor " in text
    assert "Last backup: agent-harbor-20261025-0315.tgz.enc" in text
    assert "Queue: 1 queued (any 1)" in text
    assert f"macbook-worker mlx: {SMALL}" in text
    assert "Local routing: extract_json, classify eligible; log_summary -> Claude" in text
    h.service.cfg = dataclasses.replace(h.cfg, backup_staging=tmp_path / "absent")
    line = asyncio.run(h.service.local.backup_status_line())
    assert line.startswith("Last backup: backup folder not readable") and "ALERT" in line
    assert "Last backup: not checked" in h.service.status_text()  # never lists without a timeout


def test_usage_sums_cost_per_day_per_worker(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, None, "general", "General", None)["conversation_id"]
    tid = h.db.create_task(conv, "q", None)
    local_tid = h.db.create_task(conv, "classify this", None)
    with h.db.tx() as c:  # the router's decision lives on the task (route), not on the execution
        c.execute(
            "UPDATE task SET kind='local', capability_class='classify', route='local' WHERE task_id=?",
            (local_tid,),
        )
    now = h.clock()
    rows = [
        ("mini-worker", now, 0.10, "completed", None),
        ("mini-worker", now, 0.25, "failed", None),
        ("macbook-worker", now, 0.05, "completed", "local"),
        ("macbook-worker", now - timedelta(days=1), 1.00, "completed", None),
        ("macbook-worker", now - timedelta(days=30), 9.00, "completed", None),  # outside 7 days
        ("mini-worker", now, 5.00, "leased", None),  # unfinished: not counted
    ]
    with h.db.tx() as c:
        for i, (agent, when, cost, status, route) in enumerate(rows, 1):
            c.execute(
                "INSERT INTO execution (task_id, agent_id, fencing_token, status, leased_at,"
                " lease_expires_at, ended_at, cost_usd, route, duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    local_tid if route == "local" else tid,
                    agent,
                    i,
                    status,
                    iso(when),
                    iso(when),
                    iso(when) if status != "leased" else None,
                    cost,
                    route,
                    2000,
                ),
            )
    # task 0143b: the old per-agent dollar text (service.usage_text) is gone (subscription dollars are
    # never shown as spend); the repository's per-day counts stay for diagnostics
    assert not hasattr(h.service, "usage_text")
    got = {(r["day"], r["agent_id"]): r for r in h.db.usage_by_day(7)}
    day = now.strftime("%Y-%m-%d")
    assert got[(day, "mini-worker")]["runs"] == 2 and got[(day, "mini-worker")]["failed"] == 1
    assert got[(day, "macbook-worker")]["local_runs"] == 1
    assert all(r["day"] >= (now - timedelta(days=7)).strftime("%Y-%m-%d") for r in got.values())


def test_runner_result_type_has_local_fields():
    r = RunResult(True, "x", None, None, None, None, None, None, local={"route": "local"}, model="m")
    assert r.local == {"route": "local"} and r.model == "m"
