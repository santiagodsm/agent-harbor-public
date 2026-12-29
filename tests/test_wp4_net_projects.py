"""WP4 (night 2026-10-26): source-IP allowlist, worker LAN -> Tailscale fallback, /projects
listing (timeout, absent volume), project topic binding persistence and routing."""

from __future__ import annotations

import dataclasses
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness
from telegram import Update

from agent_harbor.netpolicy import SourceAllowlist, coordinator_proof, token_kid
from agent_harbor.project_topics import binding_for, pick_token
from agent_harbor.volume_guard import VolumeUnavailable
from agent_harbor.worker import runner_claude
from agent_harbor.worker.daemon import WorkerDaemon
from agent_harbor.worker.endpoints import CoordinatorEndpoints
from agent_harbor.worker.project_workdir import WorkdirRefused, project_context, resolve_workdir
from agent_harbor.worker.tailscale_guard import CoordinatorPathUntrusted

LAN_IP = "192.168.4.74"
TS_URL = "http://100.64.0.10:8740"


def client_from(h: Harness, host: str, token: str | None = None) -> TestClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(h.app, headers=headers, client=(host, 40000))


# ---- 1. source allowlist --------------------------------------------------------------------------


def test_allowlist_unit():
    a = SourceAllowlist(("127.0.0.0/8", "192.168.4.0/22", "100.64.0.0/10"))
    for ok in ("127.0.0.1", "192.168.4.74", "192.168.7.255", "100.64.0.10", "::ffff:192.168.5.1"):
        assert a.allows(ok), ok
    for bad in ("192.168.8.1", "10.0.0.5", "8.8.8.8", "100.128.0.1", "testclient", "", None, "::1"):
        assert not a.allows(bad), bad
    with pytest.raises(ValueError):
        SourceAllowlist(())


def test_api_refuses_sources_outside_allowlist_even_with_token(tmp_path):
    h = Harness(tmp_path)
    for host in ("8.8.8.8", "192.168.1.20", "10.0.0.2"):
        c = client_from(h, host, MINI_TOKEN)
        assert c.get("/healthz").status_code == 403
        r = c.post("/v1/register", json={"protocol_version": 1})
        assert r.status_code == 403 and r.json() == {"detail": "forbidden"}
    rows = h.db.query("SELECT * FROM audit_event WHERE result='rejected'")
    assert rows and "allowlist" in rows[0]["metadata"]
    assert h.db.agent("mini-worker") is None
    # LAN, tailnet and loopback with a valid token are admitted; LAN without token is still 401
    for host in ("192.168.4.20", "100.101.1.2", "127.0.0.1"):
        c = client_from(h, host, MACBOOK_TOKEN)
        assert c.post("/v1/register", json={"protocol_version": 1}).status_code == 200, host
    assert client_from(h, "192.168.4.20").post("/v1/heartbeat", json={}).status_code == 401


def test_proof_endpoint(tmp_path):
    h = Harness(tmp_path)
    nonce = "ab" * 16
    c = client_from(h, "192.168.4.20")  # no token needed (it is never sent before the proof)
    r = c.get("/proof", params={"kid": token_kid(MACBOOK_TOKEN), "nonce": nonce})
    assert r.status_code == 200 and r.json()["proof"] == coordinator_proof(MACBOOK_TOKEN, nonce)
    assert c.get("/proof", params={"kid": "0" * 16, "nonce": nonce}).status_code == 404
    assert c.get("/proof", params={"kid": "zz", "nonce": nonce}).status_code == 422
    far = client_from(h, "8.8.8.8")
    assert far.get("/proof", params={"kid": token_kid(MACBOOK_TOKEN), "nonce": nonce}).status_code == 403


# ---- 2. worker LAN -> Tailscale fallback ---------------------------------------------------------


class FakeGuard:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, 0

    def require(self):
        self.calls += 1
        if not self.ok:
            raise CoordinatorPathUntrusted("not sending the worker token: Tailscale is not running")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make_endpoints(h, *, resolve_to=(LAN_IP,), lan_up=True, guard=None, clock=None, token=MACBOOK_TOKEN):
    seen: list[dict] = []
    coord = client_from(h, "192.168.4.20")

    def get(url, params, timeout):
        seen.append({"url": url, "params": dict(params)})
        up = lan_up["up"] if isinstance(lan_up, dict) else lan_up
        if not up:
            raise httpx.ConnectError("no route")
        assert url.startswith("http://192.168.4.")
        return coord.get("/proof", params=params)

    ep = CoordinatorEndpoints(
        TS_URL,
        "http://mac-mini.local:8740",
        token,
        ("192.168.4.0/22",),
        guard=guard or FakeGuard(),
        retry_s=300,
        resolve=lambda host, timeout: list(resolve_to),
        get=get,
        clock=clock or Clock(),
    )
    return ep, seen


def test_lan_first_without_tailscale(tmp_path):
    h = Harness(tmp_path)
    guard = FakeGuard(ok=False)  # Tailscale down: must not matter while the LAN works
    ep, seen = make_endpoints(h, guard=guard)
    assert ep.base_url() == f"http://{LAN_IP}:8740" and ep.mode == "lan"
    assert guard.calls == 0
    # the token itself never travels in the probe; only its key id and a nonce
    assert MACBOOK_TOKEN not in json.dumps(seen) and set(seen[0]["params"]) == {"kid", "nonce"}
    ep.base_url()
    assert len(seen) == 1  # remembered; no new probe within retry_s


def test_lan_impostor_or_foreign_subnet_falls_back_to_tailscale(tmp_path):
    h = Harness(tmp_path)
    # a host on the LAN that does not hold our token (it knows another one) cannot prove itself
    ep, _ = make_endpoints(h, token="c3" * 32)
    assert ep.base_url() == TS_URL and ep.mode == "tailscale"
    # the .local name resolving outside the home subnet (hotel network) is never probed
    guard = FakeGuard()
    ep, seen = make_endpoints(h, resolve_to=("10.1.2.3",), guard=guard)
    assert ep.base_url() == TS_URL and seen == [] and guard.calls == 1
    # neither path: offline (the daemon treats CoordinatorPathUntrusted as unreachable)
    ep, _ = make_endpoints(h, lan_up=False, guard=FakeGuard(ok=False))
    with pytest.raises(CoordinatorPathUntrusted):
        ep.base_url()


def test_lan_retried_periodically_and_after_failure(tmp_path):
    h = Harness(tmp_path)
    clock, state = Clock(), {"up": False}
    ep, seen = make_endpoints(h, lan_up=state, clock=clock)
    assert ep.base_url() == TS_URL
    n = len(seen)
    clock.t += 100
    assert ep.base_url() == TS_URL and len(seen) == n  # remembered, LAN not retried yet
    state["up"] = True
    clock.t += 250
    assert ep.base_url() == f"http://{LAN_IP}:8740"  # retried after retry_s, back on the LAN
    ep.failed()  # e.g. the LAN dropped mid-request
    state["up"] = False
    assert ep.base_url() == TS_URL


def test_daemon_uses_endpoints_and_resets_on_transport_error(tmp_path):
    h = Harness(tmp_path)
    ep, _ = make_endpoints(h)
    urls = []

    class Client:
        def post(self, url, json=None):
            urls.append(url)
            raise httpx.ConnectError("boom")

    d = WorkerDaemon(h.worker_cfg(), Client(), endpoints=ep)
    with pytest.raises(httpx.ConnectError):
        d.register()
    assert urls == [f"http://{LAN_IP}:8740/v1/register"] and ep.mode is None


def test_worker_settings_lan_defaults():
    from agent_harbor.worker.settings import WorkerConfig

    cfg = WorkerConfig.from_env({})
    assert cfg.coordinator_lan_url == "http://mac-mini.local:8740"
    assert cfg.lan_subnets == ("192.168.4.0/22",)
    assert WorkerConfig.from_env({"HARBOR_COORDINATOR_LAN_URL": "off"}).coordinator_lan_url == ""


# ---- 3. /projects listing ------------------------------------------------------------------------


def volume_ok(mount, uuid):
    return mount


def volume_absent(mount, uuid):
    raise VolumeUnavailable(f"{mount} is not a mounted directory")


def setup_projects(h: Harness, tmp_path, volume_check=volume_ok, timeout=5.0):
    mount = tmp_path / "HomeData"
    root = mount / "Projects"
    for d in ("MediaApp", "agent-harbor", "conversations", ".hidden"):
        (root / d).mkdir(parents=True)
    (root / "notes.txt").write_text("x")
    (root / "link").symlink_to(root / "MediaApp")
    h.service.cfg = dataclasses.replace(
        h.cfg, projects_root=root, homedata_mount=mount, projects_list_timeout_s=timeout
    )
    h.gw.projects.volume_check = volume_check
    mac = tmp_path / "mac-Projects"
    (mac / "Sample App").mkdir(parents=True)
    return root, mac


def report_macbook(h: Harness, mac):
    c = h.register(MACBOOK_TOKEN)
    body = {"projects": {"root": str(mac), "names": ["Sample App", "../evil", ".x"]}}
    assert c.post("/v1/heartbeat", json=body).status_code == 200


async def test_projects_lists_both_machines(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    root, mac = setup_projects(h, tmp_path)
    report_macbook(h, mac)
    h.bot.calls.clear()
    await h.send("/projects")
    sent = h.bot.sent()[-1]
    markup = sent["reply_markup"]
    if isinstance(markup, str):
        markup = json.loads(markup)
    if not isinstance(markup, dict):
        markup = markup.to_dict()
    labels = [row[0]["text"] for row in markup["inline_keyboard"]]
    assert labels == ["Mac mini · agent-harbor", "Mac mini · MediaApp", "MacBook · Sample App"]
    assert all(len(row[0]["callback_data"].encode()) <= 64 for row in markup["inline_keyboard"])


async def test_projects_absent_volume_lists_macbook_only(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    _, mac = setup_projects(h, tmp_path, volume_check=volume_absent)
    report_macbook(h, mac)
    await h.send("/projects")
    sent = h.bot.sent()[-1]
    assert "Mac mini drive (HomeData) is unavailable" in sent["text"]
    assert "Mac mini ·" not in json.dumps(str(sent.get("reply_markup")))
    assert "Sample App" in str(sent.get("reply_markup"))


async def test_projects_listing_times_out_without_blocking(tmp_path):
    h = Harness(tmp_path)
    await h.start()

    def hang(mount, uuid):
        time.sleep(1.0)

    setup_projects(h, tmp_path, volume_check=hang, timeout=0.1)
    t0 = time.monotonic()
    await h.send("/projects")
    assert time.monotonic() - t0 < 0.8
    text = h.bot.sent()[-1]["text"]
    assert "did not answer within 0.1 s" in text and "MacBook has not reported" in text


# ---- 4. binding persistence + routing ------------------------------------------------------------


def pick_update(bot, update_id: int, data: str) -> Update:
    return Update.de_json(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"cb{update_id}",
                "chat_instance": "ci",
                "data": data,
                "from": {"id": AUTH, "is_bot": False, "first_name": "U"},
                "message": {"message_id": 5, "date": 0, "chat": {"id": AUTH, "type": "private"}, "text": "x"},
            },
        },
        bot,
    )


async def test_pick_binds_topic_permanently_and_routes_to_owner(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    await h.start()
    _, mac = setup_projects(h, tmp_path)
    report_macbook(h, mac)
    data = pick_token("macbook-worker", "Sample App")
    assert await h.gw.handle_update(pick_update(h.bot, 900, data)) == "processed"
    created = [d for e, d in h.bot.calls if e == "createForumTopic"]
    assert created[-1]["name"] == "Sample App · MacBook"
    b = binding_for(h.db, "personal", AUTH, "macbook-worker", "Sample App")
    assert b is not None and b["path"] == f"{mac}/Sample App"
    thread = b["message_thread_id"]
    # picking again reuses the topic (no second createForumTopic)
    n = len(created)
    await h.gw.handle_update(pick_update(h.bot, 901, data))
    assert len([1 for e, _ in h.bot.calls if e == "createForumTopic"]) == n
    # persistent across a restart; a message in the topic routes to the MacBook with the workdir
    h2 = h.reopen()
    await h2.send("what is in this project?", thread_id=thread)
    task = h2.db.query("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")[0]
    assert task["target_agent"] == "macbook-worker" and task["kind"] == "chat"
    h2.register(MINI_TOKEN)
    assert h2.client(MINI_TOKEN).post("/v1/lease/next").json()["task"] is None  # not the mini's
    c = h2.register(MACBOOK_TOKEN)
    c.post("/v1/journal/replay", json={"entries": []})
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["workdir"] == {
        "machine": "macbook-worker",
        "name": "Sample App",
        "path": f"{mac}/Sample App",
        "binding_id": b["binding_id"],
    }


async def test_stale_pick_is_refused(tmp_path):
    h = Harness(tmp_path)
    await h.start()
    setup_projects(h, tmp_path)
    await h.gw.handle_update(pick_update(h.bot, 902, pick_token("mini-worker", "gone")))
    answers = [d for e, d in h.bot.calls if e == "answerCallbackQuery"]
    assert "not listed" in answers[-1]["text"]
    assert h.db.query("SELECT COUNT(*) FROM project_binding")[0][0] == 0


# ---- worker side: the project folder as working directory ----------------------------------------


def test_resolve_workdir_rules(tmp_path):
    from agent_harbor.worker.settings import WorkerConfig

    root = tmp_path / "Projects"
    (root / "p").mkdir(parents=True)
    (root / "p" / "CLAUDE.md").write_text("Use uv. Never touch prod.")
    (root / "p" / "README.md").write_text("# P\nreadme")
    cfg = WorkerConfig(projects_roots=(str(root),))
    task = {"workdir": {"path": str(root / "p"), "name": "p"}}
    assert resolve_workdir(cfg, task) == (root / "p").resolve()
    assert resolve_workdir(cfg, {}) is None
    for bad in (str(tmp_path / "elsewhere"), str(root / "p" / "sub"), "relative/p", str(root / "missing")):
        with pytest.raises(WorkdirRefused):
            resolve_workdir(cfg, {"workdir": {"path": bad}})
    # a root on HomeData: absent volume -> refused, never an internal substitute
    hd = WorkerConfig(projects_roots=("/Volumes/HomeData/Projects",))
    with pytest.raises(WorkdirRefused, match="HomeData drive is unavailable"):
        resolve_workdir(hd, {"workdir": {"path": "/Volumes/HomeData/Projects/x"}}, volume_check=volume_absent)
    text, prov = project_context(root / "p", "p")
    assert "Never touch prod." in text and "readme" in text and len(prov) == 2


def test_runner_runs_in_project_folder(tmp_path, monkeypatch):
    log = tmp_path / "claude.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
    monkeypatch.delenv("FAKE_CLAUDE_VERSION", raising=False)
    h = Harness(tmp_path)
    root = tmp_path / "Projects"
    (root / "p").mkdir(parents=True)
    (root / "p" / "CLAUDE.md").write_text("PROJECT-RULES-MARKER")
    cfg = h.worker_cfg(projects_roots=(str(root),))
    task = {
        "task_id": 1,
        "execution_id": 1,
        "prompt": "hello",
        "conversation_id": 7,
        "conversation_title": "p · MacBook",
        "workdir": {"machine": "macbook-worker", "name": "p", "path": str(root / "p")},
    }
    res = runner_claude.run_task(cfg, task, "MacBook Agent")
    assert res.ok, res.error
    call = [json.loads(x) for x in log.read_text().splitlines() if '"-p"' in x][-1]
    assert call["cwd"] == str((root / "p").resolve())
    assert "PROJECT-RULES-MARKER" in " ".join(call["argv"])
    bad = dict(task, workdir={"path": str(tmp_path / "x")})
    res = runner_claude.run_task(cfg, bad, "MacBook Agent")
    assert not res.ok and "project folder refused" in res.error


def test_workdir_and_context_time_out_as_drive_not_responding(tmp_path, monkeypatch):
    """Review fix 2: a hung drive refuses the workdir instead of freezing the worker."""
    import threading

    from agent_harbor.worker import project_workdir as pw
    from agent_harbor.worker.settings import WorkerConfig

    root = tmp_path / "Projects"
    (root / "p").mkdir(parents=True)
    cfg = WorkerConfig(projects_roots=(str(root),))
    release = threading.Event()
    monkeypatch.setattr(pw, "IO_TIMEOUT_S", 0.2)

    def hang(*_a, **_k):
        release.wait(5)

    try:
        monkeypatch.setattr(pw, "_resolve_workdir", hang)
        with pytest.raises(WorkdirRefused, match="drive not responding"):
            resolve_workdir(cfg, {"workdir": {"path": str(root / "p")}})
        monkeypatch.setattr(pw, "_project_context", hang)
        with pytest.raises(WorkdirRefused, match="drive not responding"):
            project_context(root / "p", "p")
    finally:
        release.set()  # free the homedata_io slots for later tests


async def test_pick_rebinds_when_the_bound_topic_was_deleted(tmp_path):
    """Review fix 6, task 0021: Telegram says "message thread not found" -> the shared topic repair
    creates the topic again and the SAME binding follows the new thread id."""
    from telegram.error import BadRequest

    h = Harness(tmp_path)
    await h.start()
    _, mac = setup_projects(h, tmp_path)
    report_macbook(h, mac)
    data = pick_token("macbook-worker", "Sample App")
    await h.gw.handle_update(pick_update(h.bot, 910, data))
    old = binding_for(h.db, "personal", AUTH, "macbook-worker", "Sample App")
    real_post = h.bot._post

    async def post(endpoint, data=None, **kw):
        if endpoint == "sendMessage" and (data or {}).get("message_thread_id") == old["message_thread_id"]:
            h.bot.calls.append((endpoint, dict(data or {})))
            raise BadRequest("Message thread not found")
        return await real_post(endpoint, data, **kw)

    with h.bot._unfrozen():
        h.bot._post = post
    n = len([1 for e, _ in h.bot.calls if e == "createForumTopic"])
    await h.gw.handle_update(pick_update(h.bot, 911, data))
    assert len([1 for e, _ in h.bot.calls if e == "createForumTopic"]) == n + 1
    new = binding_for(h.db, "personal", AUTH, "macbook-worker", "Sample App")
    assert new is not None and new["message_thread_id"] != old["message_thread_id"]
    assert h.db.query("SELECT COUNT(*) FROM project_binding")[0][0] == 1
    assert new["binding_id"] == old["binding_id"]
    assert h.db.query("SELECT COUNT(*) FROM audit_event WHERE operation='telegram.recreate_topic'")[0][0] == 1
    assert h.db.topic_by_thread(AUTH, new["message_thread_id"])["topic_key"] == old["topic_key"]
    last = h.bot.sent()[-1]
    assert last["message_thread_id"] == new["message_thread_id"] and "still here" in last["text"]
