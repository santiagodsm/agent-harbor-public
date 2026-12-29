"""Phase 1 worker API: auth per worker, identity = token, leases with fencing tokens."""

from __future__ import annotations

from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness


def complete(c, lease, **kw):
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
    return c.post(f"/v1/executions/{lease['execution_id']}/complete", json=body)


def test_healthz_is_open_and_says_nothing(tmp_path):
    h = Harness(tmp_path)
    # task 0040: engine_tick_age_s is None here (no engine attached in the harness)
    assert h.client(None).get("/healthz").json() == {"ok": True, "incidents": 1, "engine_tick_age_s": None}
    assert h.client(None).get("/openapi.json").status_code == 404


def test_worker_auth_required_and_per_machine(tmp_path):
    h = Harness(tmp_path)
    for token in (None, "wrong" * 13):
        c = h.client(token)
        for path in ("/v1/register", "/v1/heartbeat", "/v1/lease/next", "/v1/executions/1/complete"):
            assert c.post(path, json={}).status_code == 401, (token, path)
    rejected = h.db.query("SELECT * FROM audit_event WHERE result='rejected'")
    assert len(rejected) == 5  # sampled: 5 per client per minute (review finding 9)
    assert all("wrong" not in (r["metadata"] or "") for r in rejected)  # presented tokens are never stored
    # identity comes from the token, never from the body
    r = h.client(MACBOOK_TOKEN).post(
        "/v1/register", json={"protocol_version": 1, "hostname": "mini", "agent_id": "mini-worker"}
    )
    assert r.json()["agent_id"] == "macbook-worker"
    assert h.db.agent("mini-worker") is None


def test_register_rejects_wrong_protocol(tmp_path):
    h = Harness(tmp_path)
    assert h.client(MINI_TOKEN).post("/v1/register", json={"protocol_version": 99}).status_code == 409


def test_lease_respects_target_and_other_worker_cannot_complete(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 5, "macbook", "MacBook Pro", "macbook-worker")
    h.db.create_task(conv["conversation_id"], "for the macbook", "macbook-worker")
    mini, mac = h.register(MINI_TOKEN), h.register(MACBOOK_TOKEN)
    assert mini.post("/v1/lease/next").json()["task"] is None
    lease = mac.post("/v1/lease/next").json()["task"]
    assert lease["prompt"] == "for the macbook" and lease["fencing_token"] == 1
    r = complete(mini, lease)
    assert r.status_code == 409 and "another worker" in r.json()["detail"]
    assert complete(mac, lease).status_code == 200
    assert h.db.task(lease["task_id"])["status"] == "completed"


def test_lease_fencing_rejects_stale_completion(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 7, "all_agents", "All Agents", None)
    tid = h.db.create_task(conv["conversation_id"], "anyone", None)
    mini, mac = h.register(MINI_TOKEN), h.register(MACBOOK_TOKEN)
    old = mini.post("/v1/lease/next").json()["task"]
    h.clock.advance(h.cfg.lease_seconds + 1)  # mini went silent; the lease expires
    mac.post("/v1/heartbeat", json={})
    # Phase 2: an expired lease is never reassigned automatically; the task is reconciling
    assert mac.post("/v1/lease/next").json()["task"] is None
    assert h.db.task(tid)["status"] == "reconciling"
    assert h.db.retry_task(tid, actor=f"telegram:{AUTH}")[0]  # the owner's explicit /retry
    new = mac.post("/v1/lease/next").json()["task"]
    assert new["task_id"] == tid and new["fencing_token"] == old["fencing_token"] + 1
    # the stale worker comes back and reports: rejected, recorded as superseded, no effect
    r = complete(mini, old, result="stale answer")
    assert r.status_code == 409 and "superseded" in r.json()["detail"]
    assert h.db.execution(old["execution_id"])["status"] == "superseded"
    assert h.db.task(tid)["status"] == "assigned"
    p = mini.post(
        f"/v1/executions/{old['execution_id']}/progress", json={"fencing_token": old["fencing_token"]}
    )
    assert p.status_code == 409
    assert complete(mac, new, result="fresh answer").status_code == 200
    assert h.db.task(tid)["result"] == "fresh answer"
    assert not any("stale answer" in r["text"] for r in h.db.outbound())
    # a replay of the accepted completion is also rejected (exactly-once delivery)
    assert complete(mac, new, result="again").status_code == 409
    assert sum("fresh answer" in r["text"] for r in h.db.outbound()) == 1


def test_progress_extends_lease(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 8, "mac_mini", "Mac mini", "mini-worker")
    h.db.create_task(conv["conversation_id"], "long one", "mini-worker")
    mini = h.register(MINI_TOKEN)
    lease = mini.post("/v1/lease/next").json()["task"]
    for _ in range(3):
        h.clock.advance(h.cfg.lease_seconds - 60)
        r = mini.post(
            f"/v1/executions/{lease['execution_id']}/progress", json={"fencing_token": lease["fencing_token"]}
        )
        assert r.status_code == 200
    assert h.db.task(lease["task_id"])["status"] == "running"
    assert complete(mini, lease).status_code == 200


def test_expired_lease_reconciles_never_requeues(tmp_path):
    """Phase 2 replaces Phase 1's "requeue an expired chat lease up to 3 times"."""
    h = Harness(tmp_path)
    h.db.save_topic(AUTH, "alerts", 9, "Alerts & Approvals", None)
    conv = h.db.conversation_for(AUTH, 8, "mac_mini", "Mac mini", "mini-worker")
    tid = h.db.create_task(conv["conversation_id"], "flaky", "mini-worker")
    mini = h.register(MINI_TOKEN)
    assert mini.post("/v1/lease/next").json()["task"]["task_id"] == tid
    for _ in range(3):
        h.clock.advance(h.cfg.lease_seconds + 1)
        mini.post("/v1/heartbeat", json={})
        h.service.maintenance()
        assert mini.post("/v1/lease/next").json()["task"] is None
    assert h.db.task(tid)["status"] == "reconciling" and h.db.task(tid)["attempts"] == 1
    assert len(h.db.executions_for_task(tid)) == 1


def test_completion_stores_session_and_replies_in_topic(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 12, "mac_mini", "Mac mini", "mini-worker")
    h.db.create_task(conv["conversation_id"], "q", "mini-worker")
    mini = h.register(MINI_TOKEN)
    lease = mini.post("/v1/lease/next").json()["task"]
    assert lease["session_id"] is None
    assert complete(mini, lease, result="the answer", session_id="sess-A").status_code == 200
    assert h.db.active_session(conv["conversation_id"], "mini-worker")["session_id"] == "sess-A"
    out = h.db.pending_outbound()[-1]
    assert out["message_thread_id"] == 12 and out["text"] == "🐢 Shelly: the answer"
