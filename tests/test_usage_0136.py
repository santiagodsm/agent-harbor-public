"""Task 0136 (WP7): usage ledger, budget guard, usage page (design section 7)."""

from __future__ import annotations

import pytest

from agent_harbor.db.repository import Database
from agent_harbor.usage import ledger as L


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "agent.sqlite")
    d.migrate()
    yield d
    d.close()


API_USAGE = {
    "input_tokens": 1000,
    "output_tokens": 500,
    "cache_read_input_tokens": 5000,
    "cache_creation_input_tokens": 2000,
    "cache_creation": {"ephemeral_5m_input_tokens": 2000, "ephemeral_1h_input_tokens": 0},
    "server_tool_use": {"web_search_requests": 1},
}


def test_cost_math_sonnet_and_opus_with_cache_and_search():
    u = L.usage_from_api(API_USAGE)
    # Sonnet 5.5: 1000*2 + 500*10 + 5000*0.10 + 2000*2.50 = 12,500 per MTok -> $0.0125 + $0.01 search
    assert L.compute_cost("claude-sonnet-5-5", u) == pytest.approx(0.0225)
    # Opus 5.5: 1000*4 + 500*20 + 5000*0.20 + 2000*5 = 25,000 -> $0.025 + $0.01
    assert L.compute_cost("claude-opus-5-5", u) == pytest.approx(0.035)


def test_cache_write_without_split_counts_as_5m_and_1h_priced_2x():
    u = L.usage_from_api({"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 1_000_000})
    assert u.cache_write_5m_tokens == 1_000_000
    assert L.compute_cost("claude-sonnet-5-5", u) == pytest.approx(2.5)
    u1 = L.Usage(cache_write_1h_tokens=1_000_000)
    assert L.compute_cost("claude-sonnet-5-5", u1) == pytest.approx(4.0)


def test_unknown_model_priced_at_highest_rate_never_under_counts():
    u = L.Usage(input_tokens=1_000_000)
    assert L.compute_cost("claude-mystery-9", u) == pytest.approx(5.0)


def test_record_call_into_db_real_and_notional(db):
    rid = L.record_call(
        db,
        path="fast",
        model="claude-sonnet-5-5",
        cost_kind="real",
        usage=API_USAGE,
        latency_ms=900,
        ttft_ms=400,
        conversation_id=3,
        message_preview="hola   que tal " * 10,
    )
    assert rid
    r = db.one("SELECT * FROM llm_call WHERE id=?", (rid,))
    assert r["cost_kind"] == "real" and r["cost_usd"] == pytest.approx(0.0225)
    assert r["cache_read_tokens"] == 5000 and r["web_searches"] == 1
    assert len(r["message_preview"]) == 60 and "  " not in r["message_preview"]
    n = L.record_call(
        db, path="chat_cli", model="claude-opus-5-5", cost_kind="notional", cost_usd=0.31, execution_id=77
    )
    assert n
    # a re-delivered completion for the same execution is not counted twice
    assert (
        L.record_call(db, path="chat_cli", model="x", cost_kind="notional", cost_usd=0.31, execution_id=77)
        is None
    )
    assert db.one("SELECT COUNT(*) c FROM llm_call WHERE execution_id=77")["c"] == 1


def test_record_call_callable_sink_and_never_raises(db):
    seen = []
    sink = lambda row: seen.append(row) or 5  # noqa: E731
    assert L.record_call(sink, path="fast", model="claude-sonnet-5-5", cost_kind="real") == 5
    assert seen[0]["cost_usd"] == 0.0
    assert L.record_call(db, path="nope", model="m", cost_kind="real") is None  # logged, not raised
    with pytest.raises(ValueError):
        L.build_row(path="fast", model="m", cost_kind="free")


# ---- budget guard -------------------------------------------------------------------------------

from datetime import UTC, datetime  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from phase1_helpers import AUTH, MINI_TOKEN, Harness  # noqa: E402

from agent_harbor.awareness import switches as SW  # noqa: E402
from agent_harbor.coordinator.api import create_app  # noqa: E402
from agent_harbor.usage import budget as B  # noqa: E402
from agent_harbor.usage import page as P  # noqa: E402
from agent_harbor.usage.client import UsageClient  # noqa: E402

NOW = datetime(2026, 11, 15, 18, 0, tzinfo=UTC)


@pytest.fixture
def tz(monkeypatch):
    monkeypatch.setenv("TZ", "America/Denver")


@pytest.fixture
def clocked(tmp_path, tz):
    d = Database(tmp_path / "agent.sqlite", clock=lambda: NOW)
    d.migrate()
    yield d
    d.close()


def _spend(db, usd, ts=None):
    L.record_call(
        db,
        path="fast",
        model="claude-sonnet-5-5",
        cost_kind="real",
        cost_usd=usd,
        ts=ts or "2026-11-10T12:00:00.000000Z",
    )


def _set_budget(db, usd):
    from agent_harbor.awareness import settings as S

    with db.tx() as c:  # the row an approved /settings card writes
        S._put(c, "owner", "personal:owner", "budget.api_monthly_usd", str(usd), 1, None, db.now())


def test_month_bounds_in_his_zone():
    month, start, end = B.month_bounds(datetime(2026, 12, 1, 3, 0, tzinfo=UTC), "America/Denver")
    assert month == "2026-11"  # 20:00 on Nov 30 in Denver
    assert start == datetime(2026, 11, 1, 6, 0, tzinfo=UTC) and end == datetime(2026, 12, 1, 7, 0, tzinfo=UTC)


def test_status_real_only_and_levels(clocked):
    db = clocked
    L.record_call(
        db,
        path="chat_cli",
        model="m",
        cost_kind="notional",
        cost_usd=500.0,
        execution_id=1,
        ts="2026-11-10T00:00:00.000000Z",
    )
    _spend(db, 50.0)
    _spend(db, 999.0, ts="2026-10-31T05:00:00.000000Z")  # Oct 30 23:00 Denver: last month
    st = B.status(db)
    assert st.spent_usd == 50.0 and st.budget_usd == 100 and st.level == "ok" and st.fast_path_allowed
    _spend(db, 30.0)
    assert B.status(db).level == "warn" and B.status(db).fast_path_allowed
    _spend(db, 20.0)
    st = B.status(db)
    assert st.level == "over" and not st.fast_path_allowed
    _set_budget(db, 200)  # he raises it: fast path back on
    assert B.status(db).fast_path_allowed
    _set_budget(db, 0)  # 0 = no API spending
    assert not B.status(db).fast_path_allowed


def test_guard_caches_60s_and_fails_closed():
    t = [0.0]
    calls = []

    def fetch():
        calls.append(1)
        if len(calls) >= 3:
            raise RuntimeError("down")
        return {**B.BudgetStatus.closed().to_dict(), "level": "ok", "fast_path_allowed": True}

    g = B.BudgetGuard(fetch, clock=lambda: t[0])
    assert g.allows_fast_path() and g.allows_fast_path() and len(calls) == 1
    t[0] = 61
    assert g.allows_fast_path() and len(calls) == 2
    t[0] = 122  # fetch fails: last good value for up to 5 minutes
    assert g.allows_fast_path()
    t[0] = 61 + 301
    assert not g.allows_fast_path()  # stale: fail closed
    assert not B.BudgetGuard(lambda: 1 / 0).allows_fast_path()  # never known: closed


def test_alert_80_once_then_100_once_and_rearm(clocked, tmp_path):
    db = clocked
    creds = tmp_path / "claude.env"
    creds.write_text("PUSHOVER_APP_TOKEN=t\nPUSHOVER_USER_KEY=u\n")
    sent = []

    def sender(c, title, msg, prio):
        sent.append((title, prio))
        return True

    paths = (tmp_path / "missing.env", creds)
    _spend(db, 10.0)
    assert B.check_alerts(db, paths, sender=sender) == [] and sent == []
    _spend(db, 75.0)
    assert B.check_alerts(db, paths, sender=sender) == ["warn"]
    assert B.check_alerts(db, paths, sender=sender) == []  # once
    _spend(db, 20.0)
    assert B.check_alerts(db, paths, sender=sender) == ["over"]
    assert B.check_alerts(db, paths, sender=sender) == []
    assert [p for _, p in sent] == [0, 1] and "80%" in sent[0][0]
    _set_budget(db, 1000)  # raised: re-armed
    assert B.check_alerts(db, paths, sender=sender) == []
    assert db.one("SELECT * FROM budget_state")["alerted_80_at"] is None


def test_alert_failed_send_retries_later_not_every_round(clocked, tmp_path):
    db = clocked
    B._LAST_FAILED.clear()
    _spend(db, 90.0)
    assert B.check_alerts(db, (tmp_path / "none.env",)) == []  # no creds: not marked
    assert db.one("SELECT alerted_80_at FROM budget_state")["alerted_80_at"] is None
    n = db.one("SELECT COUNT(*) c FROM audit_event WHERE operation='usage.budget_alert'")["c"]
    B.check_alerts(db, (tmp_path / "none.env",))
    assert db.one("SELECT COUNT(*) c FROM audit_event WHERE operation='usage.budget_alert'")["c"] == n
    B._LAST_FAILED.clear()


def test_jump_past_100_sends_one_message_not_two(clocked, tmp_path):
    db = clocked
    creds = tmp_path / "c.env"
    creds.write_text("PUSHOVER_APP_TOKEN=t\nPUSHOVER_USER_KEY=u\n")
    sent = []
    _spend(db, 150.0)
    B.check_alerts(db, (creds,), sender=lambda *a: sent.append(a) or True)
    B.check_alerts(db, (creds,), sender=lambda *a: sent.append(a) or True)
    assert len(sent) == 1


# ---- worker API + completion rows -----------------------------------------------------------------


def test_worker_api_records_fast_call_and_serves_budget(tmp_path, tz):
    h = Harness(tmp_path)
    app = create_app(h.service, {MINI_TOKEN: "mini-worker"})
    c = TestClient(app, headers={"Authorization": f"Bearer {MINI_TOKEN}"}, client=("127.0.0.1", 50000))
    uc = UsageClient(lambda path, json: c.post(path, json=json))
    rid = L.record_call(
        uc.post_row, path="fast", model="claude-opus-5-5", cost_kind="real", usage=API_USAGE, ttft_ms=700
    )
    r = h.db.one("SELECT * FROM llm_call WHERE id=?", (rid,))
    assert r["agent"] == "mini-worker" and r["cost_usd"] == pytest.approx(0.035) and r["ttft_ms"] == 700
    b = uc.budget()
    assert b["spent_usd"] == pytest.approx(0.035) and b["fast_path_allowed"] is True
    assert B.BudgetGuard(uc.budget).allows_fast_path()
    # notional rows cannot be posted by a worker; no token -> 401
    assert c.post("/v1/usage/calls", json={"cost_kind": "notional"}).status_code == 422
    anon = TestClient(app, client=("127.0.0.1", 50000))
    assert anon.post("/v1/usage/budget").status_code == 401


def test_completion_writes_one_notional_row_with_tokens(tmp_path):
    h = Harness(tmp_path)
    cid = h.db.conversation_for(AUTH, 0, "general", "General", None)["conversation_id"]
    tid = h.db.create_task(cid, "hola que tal", "mini-worker", lane="chat", priority=0)
    c = h.register(MINI_TOKEN)
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["task_id"] == tid
    raw = {
        "usage": {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 900},
        "modelUsage": {"claude-opus-5-5": {"costUSD": 0.3}, "claude-haiku-x": {"costUSD": 0.01}},
    }
    body = {
        "fencing_token": lease["fencing_token"],
        "status": "completed",
        "result": "ok",
        "cost_usd": 0.31,
        "duration_ms": 8000,
        "usage": L.usage_report(raw),
    }
    assert c.post(f"/v1/executions/{lease['execution_id']}/complete", json=body).status_code == 200
    assert c.post(f"/v1/executions/{lease['execution_id']}/complete", json=body).status_code == 409
    rows = h.db.query("SELECT * FROM llm_call")
    assert len(rows) == 1
    r = rows[0]
    assert (r["path"], r["cost_kind"], r["model"], r["cost_usd"]) == (
        "chat_cli",
        "notional",
        "claude-opus-5-5",
        0.31,
    )
    assert (
        r["cache_read_tokens"] == 900 and r["latency_ms"] == 8000 and r["message_preview"] == "hola que tal"
    )


def test_backfill_turns_old_executions_into_notional_rows(tmp_path):
    db = Database(tmp_path / "a.sqlite")
    # migrate to 52, add executions, then 53+54
    from agent_harbor.db import repository as R

    files = R.migration_files()
    orig = R.migration_files
    R.migration_files = lambda: [f for f in files if f[0] <= 52]
    try:
        db.migrate()
    finally:
        R.migration_files = orig
    cid = db.conversation_for(AUTH, 0, "general", "General", None)["conversation_id"]
    t1 = db.create_task(cid, "x", "mini-worker", lane="chat", priority=0)
    t2 = db.create_task(cid, "y", "mini-worker")
    with db.tx() as c:
        for t, cost, ts in (
            (t1, 0.3, "2026-11-01T00:00:00.000000Z"),
            (t2, 0.1, "2026-11-02T00:00:00.000000Z"),
            (t2, 0.5, "2026-10-01T00:00:00.000000Z"),
            (t2, None, "2026-11-03T00:00:00.000000Z"),
        ):
            c.execute(
                "INSERT INTO execution (task_id, agent_id, fencing_token, status, leased_at,"
                " lease_expires_at, ended_at, cost_usd)"
                " VALUES (?, 'mini-worker', abs(random()) % 100000, 'completed', ?, ?, ?, ?)",
                (t, ts, ts, ts, cost),
            )
    db.migrate()
    rows = db.query("SELECT path, cost_usd, status FROM llm_call ORDER BY ts")
    assert [(r["path"], r["cost_usd"], r["status"]) for r in rows] == [
        ("chat_cli", 0.3, "backfill"),
        ("batch", 0.1, "backfill"),
    ]
    db.close()


# ---- page ---------------------------------------------------------------------------------------


def _page_client(db, expected=None, on=True):
    return TestClient(P.create_app(db, expected=expected, switch=lambda: on), client=("127.0.0.1", 50000))


def test_page_403_without_tailnet_login_200_with(clocked):
    db = clocked
    c = _page_client(db)
    assert c.get("/usage").status_code == 403
    assert c.get("/usage/data.json").status_code == 403
    assert c.get("/usage", headers={"Tailscale-User-Login": ""}).status_code == 403
    r = c.get("/usage", headers={"Tailscale-User-Login": "him@example.com"})
    assert r.status_code == 200 and "Agent Harbor usage" in r.text and "platform.claude.com/usage" in r.text
    assert r.headers["cache-control"] == "no-store"
    c2 = _page_client(db, expected="him@example.com")
    assert c2.get("/usage", headers={"Tailscale-User-Login": "other@example.com"}).status_code == 403
    assert c2.get("/usage", headers={"Tailscale-User-Login": "him@example.com"}).status_code == 200
    assert _page_client(db, on=False).get("/usage", headers={"Tailscale-User-Login": "x"}).status_code == 404


def test_page_numbers_credits_and_escaping(clocked):
    db = clocked
    _spend(db, 120.0, ts="2026-11-15T17:00:00.000000Z")
    L.record_call(
        db,
        path="fast",
        model="claude-sonnet-5-5",
        cost_kind="real",
        usage=API_USAGE,
        latency_ms=1200,
        ttft_ms=500,
        message_preview="<script>alert(1)</script>",
        ts="2026-11-15T17:30:00.000000Z",
    )
    L.record_call(
        db,
        path="chat_cli",
        model="claude-opus-5-5",
        cost_kind="notional",
        cost_usd=0.4,
        execution_id=9,
        latency_ms=9000,
        ts="2026-11-15T17:40:00.000000Z",
    )
    d = P.data(db)
    assert d["credits"]["used_usd"] == 100 and d["credits"]["remaining_usd"] == 0
    assert d["credits"]["out_of_pocket_usd"] == pytest.approx(20.0225)
    today = {(r["path"], r["model"]): r for r in d["windows"]["today"]}
    assert today[("chat_cli", "claude-opus-5-5")]["notional_usd"] == 0.4
    assert today[("chat_cli", "claude-opus-5-5")]["real_usd"] == 0
    assert d["cache_hit_fast_month"]["rate"] == pytest.approx(5000 / 8000)
    assert d["latency_7d"]["fast_ttft"]["p50_ms"] == 500 and d["latency_7d"]["chat_cli"]["n"] == 1
    assert len(d["daily"]) == 30 and d["daily"][-1]["real_usd"] > 120
    html_ = P.render(d)
    assert "<script>alert" not in html_ and "&lt;script&gt;" in html_
    assert "reached: fast path paused" in html_


def test_page_renders_with_an_empty_table(clocked):
    r = _page_client(clocked).get("/usage", headers={"Tailscale-User-Login": "x"})
    assert r.status_code == 200 and "No calls." in r.text


def test_switch_key_registered():
    assert "usage_page" in SW.KEYS and "fast_path" in SW.KEYS


def test_settings_budget_shows_and_proposes(tmp_path, tz):
    import asyncio

    from agent_harbor import profile as PF
    from agent_harbor import profile_seed

    h = Harness(tmp_path)
    PF.ProfileStore(h.db).ensure_seed("owner", AUTH, profile_seed.SEED, profile_seed.SOURCES)
    asyncio.run(h.send("/settings budget"))
    asyncio.run(h.send("/settings budget $150"))
    texts = "\n".join(m.get("text", "") for m in h.bot.sent())
    assert "API budget" in texts and "of $100" in texts
    ch = h.db.one("SELECT * FROM setting_change ORDER BY change_id DESC LIMIT 1")
    assert ch is not None and ch["key"] == "budget.api_monthly_usd" and ch["new_value"] == "150"
