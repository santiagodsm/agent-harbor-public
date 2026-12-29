"""Task 0102 (F3): job self-repair and the first-start sweep (handoff 2026-10-29 section 5 item 1.7,
section 17 "cards held to 07:40", section 18 "0102 F3")."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness
from test_ask_tool import btn, callback

from agent_harbor import job_repair as JR
from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import models as M
from agent_harbor.engine import jobs as J
from agent_harbor.engine.act import CallContext
from agent_harbor.engine.scheduler import Engine
from agent_harbor.engine.store import EngineStore, JobSpec

P, SC = "owner", "personal:owner"
JOB2_ERROR = "ValueError: this run job has no page to read; only web extractions have a runner yet"


@pytest.fixture(autouse=True)
def _utc(monkeypatch, _awareness_switches_legacy, tmp_path):
    monkeypatch.setenv("TZ", "UTC")
    JR._SWEPT.clear()
    # 0117: conftest turns every night switch off; this suite runs with `job_repair` on
    from agent_harbor.awareness import switches as SW

    sw = tmp_path / "awareness-f3.json"
    data = json.loads(_awareness_switches_legacy.read_text())
    sw.write_text(json.dumps({**data, "job_repair": True}))
    SW.set_path(sw)


@pytest.fixture
def h(tmp_path) -> Harness:
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    return h


def make_job(h, *, kind="run", creator="shelly", title="Morning brief", config=None, brief="", schedule=None):
    store = EngineStore(h.db)
    return store.create_job(
        JobSpec(
            caller="shelly",
            scope=SC,
            owner=P,
            creator=creator,
            kind=kind,
            title=title,
            schedule=schedule or ("cron 32 7 * * *" if kind != "watch" else "every 30m"),
            tz="UTC",
            brief=brief,
            config=config or {},
        )
    )


def fail_run(h, job_id: int, error: str = JOB2_ERROR) -> int:
    """One failed run through EngineStore.finish_run (the path every job runner takes)."""
    store = EngineStore(h.db)
    job = store.job(job_id)
    slot = h.db.clock() + timedelta(seconds=h.next_uid())
    run_id = store.insert_run(job, slot, "dispatched", late=False)
    store.finish_run(run_id, False, error)
    return run_id


def register(h):
    from agent_harbor.worker import engine_email as W

    c = h.client(MINI_TOKEN)
    reg = {
        "protocol_version": 1,
        "hostname": "h",
        "claude_version": "2.1.311",
        "capabilities": {W.ENGINE_CAPABILITY: True},
    }
    assert c.post("/v1/register", json=reg).status_code == 200
    return c


def run_step(h, c, monkeypatch, answer: dict, seen: dict | None = None):
    """Lease the next step, run the REAL worker step with a fake Claude session, complete it."""
    from agent_harbor.worker import engine_email as W

    lease = c.post("/v1/lease/next").json()["task"]
    calls = seen if seen is not None else {}

    def fake(cfg, system, prompt, schema, model, timeout_s, tick):
        calls.update(system=system, prompt=prompt, schema=schema, model=model)
        return answer, 0.03

    monkeypatch.setattr(JR, "SESSION", fake)
    monkeypatch.setattr(JR, "MEMORY_GATE", lambda: (True, ""))
    res = W.run_engine_task(None, lease, "mini")
    assert res.ok, res
    r = c.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={
            "fencing_token": lease["fencing_token"],
            "status": "completed",
            "result": res.result,
            "cost_usd": 0.03,
        },
    )
    assert r.status_code == 200, r.text
    return lease, calls


def deliver(h, repair_id: int, proposal: dict) -> None:
    """The coordinator side of a finished diagnosis (no worker), for the cap tests."""
    row = JR._row(h.db, repair_id)
    spec = {"args": {"job": str(row["job_id"]), "repair": str(repair_id)}, "person": P, "scope": SC}
    rep = {"text": json.dumps({"proposal": proposal}), "model": "sonnet", "cost_usd": 0.03, "model_run": True}
    JR.preview_delivered(h.service, spec, {"task_id": row["diagnosis_task_id"]}, True, rep)


def repairs(h, job_id):
    return h.db.query("SELECT * FROM job_repair WHERE job_id=? ORDER BY repair_id", (job_id,))


def lines(h):
    return h.db.query("SELECT * FROM outbound_message WHERE kind=? ORDER BY id", (JR.OUT_KIND,))


DROP = {
    "action": "drop",
    "duplicate_of": "feature:today_summary",
    "reason": "It repeats the 07:30 today summary.",
}


# ---- job 2 ----------------------------------------------------------------------------------------


def test_job2_fixture_drops_duplicate_of_today_summary_at_tell_and_undo_restores_exactly(h, monkeypatch):
    jid = make_job(h)  # job 2: a run job Shelly created, empty config, no runner
    eng = Engine(EngineStore(h.db), h.cfg.home / "maint", handlers={"run": h.service.web.run_handler})
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    h.clock.t = datetime.fromisoformat(job["next_run_at"].replace("Z", "+00:00")) + timedelta(seconds=5)
    before = JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,)))
    assert eng.tick()["fired"] == 1  # the real handler raises "no page to read": the run fails
    (row,) = repairs(h, jid)
    assert (row["trigger_kind"], row["status"], row["action"]) == ("run_failed", "proposed", "none")
    assert json.loads(row["before_json"])["config"] == "{}" and row["person"] == P and row["scope"] == SC
    t = h.db.task(row["diagnosis_task_id"])
    assert json.loads(t["prompt"])["deliver"] == "telegram"
    snap_before_repair = JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,)))

    c = register(h)
    lease, seen = run_step(h, c, monkeypatch, DROP)
    assert lease["engine"]["model"] == "sonnet" and seen["model"] == "sonnet"
    assert seen["schema"] == JR.SCHEMA and "feature:today_summary" in seen["prompt"]
    assert "no page to read" in seen["prompt"] and "BEGIN UNTRUSTED DATA" in seen["prompt"]

    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    (row,) = repairs(h, jid)
    assert job["status"] == "cancelled"  # drop = a status change, the row stays
    assert (row["status"], row["level"], row["action"], row["duplicate_of"]) == (
        "applied",
        "tell",
        "drop",
        "feature:today_summary",
    )
    assert row["model"] == "sonnet" and row["cost_usd"] == 0.03
    usage = h.db.query("SELECT kind, model FROM engine_usage")
    assert [(u["kind"], u["model"]) for u in usage] == [("job_repair", "sonnet")]
    (line,) = lines(h)
    assert "turned off job" in line["text"] and "Morning brief" in line["text"]
    undo = btn(line["reply_markup"], "Undo")

    import asyncio

    asyncio.run(h.gw.handle_update(callback(h, undo)))
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    assert JR.snapshot(job) == snap_before_repair  # status, config and every other field, exactly
    assert job["status"] == before["status"] == "active" and job["config"] == "{}"
    (row,) = repairs(h, jid)
    assert row["status"] == "undone" and json.loads(row["diagnosis"])["outcome"] == "undone"
    # pressed twice: nothing more
    asyncio.run(h.gw.handle_update(callback(h, undo)))
    assert JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))) == snap_before_repair


# ---- validation -----------------------------------------------------------------------------------


def test_fix_config_rejects_a_field_outside_the_allowlist(h):
    jid = make_job(h)
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    for patch, why in (
        ({"creator": "owner"}, "field not allowed: creator"),
        ({"status": "active"}, "field not allowed: status"),
        ({"config": {"login": "me"}}, "config field not allowed: login"),
        (
            {"config": {"source": "web", "url": "https://example.com", "preferences": {"to": "a@b.c"}}},
            "recipients",
        ),
    ):
        with pytest.raises(JR.Refused, match=why):
            JR.validate(h.db, job, {"action": "fix_config", "patch": patch})
    # allowed fields work: the run job becomes a web extraction
    after, _ = JR.validate(
        h.db,
        job,
        {"action": "fix_config", "patch": {"config": {"source": "web", "url": "https://example.com/news"}}},
    )
    assert json.loads(after["config"])["source"] == "web" and after["status"] == "active"
    # end to end: a refused proposal changes nothing and is recorded
    r = JR.diagnose(h.db, P, SC, jid, trigger="manual")
    assert r.ok
    deliver(h, r.data["repair_id"], {"action": "fix_config", "patch": {"creator": "owner"}, "reason": "x"})
    row = JR._row(h.db, r.data["repair_id"])
    assert row["status"] == "refused" and "creator" in json.loads(row["diagnosis"])["refused"]
    assert JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))) == JR.snapshot(job)


def test_convert_kind_to_an_unknown_kind_or_one_without_a_runner_is_refused(h):
    jid = make_job(h)
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    with pytest.raises(JR.Refused, match="unknown job kind 'digest'"):
        JR.validate(h.db, job, {"action": "convert_kind", "kind": "digest"})
    with pytest.raises(JR.Refused, match="no runner"):
        JR.validate(h.db, job, {"action": "convert_kind", "kind": "wake"})
    with pytest.raises(JR.Refused, match="no runner"):
        JR.validate(
            h.db, job, {"action": "convert_kind", "kind": "watch", "patch": {"config": {"source": "folder"}}}
        )
    after, _ = JR.validate(h.db, job, {"action": "convert_kind", "kind": "remind"})
    assert after["kind"] == "remind"
    assert (
        J.has_runner("remind", {}) and not J.has_runner("run", {}) and J.has_runner("run", {"source": "web"})
    )


def test_m1_messages_watch_is_a_registered_runner():
    """0117 fix e: M1's text messages watch counts as runnable for job repair (registered in
    engine/jobs.py, independent of import order), and a messages watch is routed by email_path."""
    import subprocess
    import sys

    from agent_harbor import messages_watch as MWATCH

    assert J.has_runner("watch", {"source": MWATCH.SOURCE, "awareness": True})
    assert "messages" in J.runners()["watch"]
    assert not J.has_runner("run", {"source": "messages"})  # only the watch kind
    # a fresh interpreter that imports only engine.jobs already has it
    code = "from agent_harbor.engine import jobs as J; print(J.has_runner('watch', {'source': 'messages'}))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "True", out.stderr


def test_drop_needs_a_duplicate_that_really_exists(h):
    jid = make_job(h)
    other = make_job(h, kind="remind", title="Water plants")
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    with pytest.raises(JR.Refused, match="no other job 999"):
        JR.validate(h.db, job, {"action": "drop", "duplicate_of": "job:999"})
    with pytest.raises(JR.Refused, match="no other job"):
        JR.validate(h.db, job, {"action": "drop", "duplicate_of": f"job:{jid}"})  # itself
    with pytest.raises(JR.Refused, match="no built-in feature 'horoscope'"):
        JR.validate(h.db, job, {"action": "drop", "duplicate_of": "feature:horoscope"})
    with pytest.raises(JR.Refused, match="duplicate_of or purposeless"):
        JR.validate(h.db, job, {"action": "drop"})
    assert JR.validate(h.db, job, {"action": "drop", "duplicate_of": f"job:{other}"})[1] == f"job:{other}"
    assert JR.validate(h.db, job, {"action": "drop", "purposeless": True})[0]["status"] == "cancelled"


# ---- risky cases: ask, not tell -----------------------------------------------------------------------


def test_job_created_by_owner_dropped_is_an_ask_card_and_apply_works(h):
    import asyncio

    jid = make_job(h, creator="owner", title="My morning note")
    snap = JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,)))
    r = JR.diagnose(h.db, P, SC, jid)
    deliver(h, r.data["repair_id"], DROP)
    row = JR._row(h.db, r.data["repair_id"])
    assert (row["status"], row["level"]) == ("asked", "ask")
    assert JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))) == snap  # not dropped
    (card,) = lines(h)
    assert "needs your OK" in card["text"] and "you created this job" in card["text"]
    apply_cb = btn(card["reply_markup"], "Apply")
    asyncio.run(h.gw.handle_update(callback(h, apply_cb, user=AUTH + 1)))  # a stranger: refused
    assert JR._row(h.db, row["repair_id"])["status"] == "asked"
    asyncio.run(h.gw.handle_update(callback(h, apply_cb)))
    row = JR._row(h.db, row["repair_id"])
    assert (row["status"], row["level"]) == ("applied", "ask")
    assert h.db.one("SELECT status FROM job WHERE job_id=?", (jid,))["status"] == "cancelled"
    assert any("Undo" in (x["reply_markup"] or "") for x in lines(h))


def test_job_that_sends_mail_is_asked_and_keep_leaves_it_alone(h):
    import asyncio

    jid = make_job(h, title="Weekly note to the school", brief="Send an email to the teacher every Friday.")
    r = JR.diagnose(h.db, P, SC, jid)
    deliver(
        h,
        r.data["repair_id"],
        {"action": "convert_kind", "kind": "remind", "reason": "A reminder is enough."},
    )
    row = JR._row(h.db, r.data["repair_id"])
    assert (
        row["status"] == "asked" and h.db.one("SELECT kind FROM job WHERE job_id=?", (jid,))["kind"] == "run"
    )
    (card,) = lines(h)
    assert "it sends mail or texts" in card["text"]
    asyncio.run(h.gw.handle_update(callback(h, btn(card["reply_markup"], "Keep as is"))))
    row = JR._row(h.db, row["repair_id"])
    assert row["status"] == "refused" and json.loads(row["diagnosis"])["outcome"] == "kept"
    h.clock.advance(86400)
    fail_run(h, jid)  # a later failure: hands off for 30 days after his Keep
    assert len(repairs(h, jid)) == 1


def test_money_and_pause_rules():
    job = {"title": "Pay the water bill", "brief": "", "config": "{}", "creator": "shelly"}
    assert JR.risk_reasons(job, "fix_config") == ["it involves money"]
    assert JR.risk_reasons(job, "pause") == []  # stopping a job is always safe
    calm = {
        "title": "Morning brief",
        "brief": "calendar, weather and important emails",
        "config": "{}",
        "creator": "shelly",
    }
    assert JR.risk_reasons(calm, "drop") == []


# ---- caps -----------------------------------------------------------------------------------------------


def test_no_daily_repair_cap_and_two_failed_repairs_pause_and_tell(h):
    """Task 0143b: no one-repair-a-day cap; two repairs that made no progress pause the job (loop
    detection)."""
    jid = make_job(h, config={"source": "web", "url": "https://example.com/a"}, schedule="cron 0 8 * * *")
    fail_run(h, jid, "fetch failed: 404")  # run job: diagnosed at the first failure
    (r1,) = repairs(h, jid)
    assert r1["trigger_kind"] == "run_failed"
    deliver(
        h,
        r1["repair_id"],
        {
            "action": "fix_config",
            "patch": {"config": {"url": "https://example.com/b"}},
            "reason": "New page.",
        },
    )
    assert JR._row(h.db, r1["repair_id"])["status"] == "applied"
    fail_run(h, jid, "fetch failed: 404")  # the fix did not work: a new diagnosis the same day
    rows = repairs(h, jid)
    assert len(rows) == 2 and rows[0]["status"] == "failed" and rows[1]["status"] == "proposed"
    assert json.loads(rows[0]["diagnosis"])["outcome"] == "fix_failed"
    deliver(
        h, rows[1]["repair_id"], {"action": "fix_config", "patch": {"owner": "x"}, "reason": "y"}
    )  # refused
    rows = repairs(h, jid)
    assert [r["status"] for r in rows] == ["failed", "refused", "applied"]
    assert rows[2]["action"] == "pause" and rows[2]["level"] == "tell"
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    assert job["status"] == "paused"
    assert any("paused job" in x["text"] and "Undo" in (x["reply_markup"] or "") for x in lines(h))
    # paused: further failures start nothing
    h.clock.advance(86400)
    assert not JR.diagnose(h.db, P, SC, jid).ok


def test_watch_jobs_wait_for_two_failures_in_a_row(h):
    jid = make_job(h, kind="watch", config={"source": "mail"}, title="School mail")
    # task 0127: transient failures (timeouts) no longer count, so the test uses a lasting error
    fail_run(h, jid, "probe failed: mailbox School not found")
    assert repairs(h, jid) == []
    fail_run(h, jid, "probe failed: mailbox School not found")
    (row,) = repairs(h, jid)
    assert row["trigger_kind"] == "consecutive_failures"


def test_switch_off_starts_nothing(h, tmp_path):
    from agent_harbor.awareness import switches as SW

    p = tmp_path / "off.json"
    p.write_text(json.dumps({"job_repair": False, "summaries": False}))
    SW.set_path(p)
    try:
        jid = make_job(h)
        fail_run(h, jid)
        assert repairs(h, jid) == []
        assert not JR.diagnose(h.db, P, SC, jid).ok
    finally:
        SW.set_path(None)


# ---- first-start sweep: lines held to 07:40 ---------------------------------------------------------------


def test_sweep_after_deploy_holds_its_lines_until_0740_and_never_in_quiet_hours(h):
    jid = make_job(h)
    with h.db.tx() as c:  # job 2 failed this morning before the deploy (no repair code then)
        c.execute("UPDATE job SET consecutive_failures=1 WHERE job_id=?", (jid,))
    h.clock.t = datetime(2026, 10, 30, 2, 0, tzinfo=UTC)
    JR.sweep(h.service, h.db.clock())
    (row,) = repairs(h, jid)
    assert row["trigger_kind"] == "sweep" and row["hold_until"].startswith("2026-10-30T07:40")
    JR.sweep(h.service, h.db.clock())  # once per process start
    assert len(repairs(h, jid)) == 1
    deliver(h, row["repair_id"], DROP)
    row = JR._row(h.db, row["repair_id"])
    assert row["status"] == "applied" and lines(h) == []  # applied, line held
    h.clock.t = datetime(2026, 10, 30, 7, 30, tzinfo=UTC)
    JR.sweep(h.service, h.db.clock())
    assert lines(h) == []
    h.clock.t = datetime(2026, 10, 30, 7, 41, tzinfo=UTC)
    JR.sweep(h.service, h.db.clock())
    (line,) = lines(h)
    assert "turned off job" in line["text"] and "Undo" in line["reply_markup"]
    assert JR._row(h.db, row["repair_id"])["hold_until"] is None
    JR.sweep(h.service, h.db.clock())
    assert len(lines(h)) == 1  # posted once


def test_a_line_due_in_quiet_hours_waits_for_the_morning(h):
    jid = make_job(h)
    h.clock.t = datetime(2026, 10, 30, 23, 0, tzinfo=UTC)
    r = JR.diagnose(h.db, P, SC, jid)
    deliver(h, r.data["repair_id"], DROP)
    assert lines(h) == [] and JR._row(h.db, r.data["repair_id"])["hold_until"].startswith("2026-10-31T07:40")
    h.clock.t = datetime(2026, 10, 31, 7, 45, tzinfo=UTC)
    JR.post_held(h.db, h.db.clock())
    assert len(lines(h)) == 1


# ---- engine ops, preview, model policy -------------------------------------------------------------------


def test_engine_ops_list_run_and_undo(h):
    jid = make_job(h)
    desk = h.service.engine_desk
    ctx = CallContext("shelly", SC, P, "shelly", "chat", None, None)
    res = desk.call(ctx, "job_repair_run", {"job": jid})
    assert res.status == "ok", res.text
    rid = res.data["repair_id"]
    deliver(h, rid, DROP)
    res = desk.call(ctx, "job_repair_list", {})
    assert res.status == "ok" and f"#{rid} job {jid}: drop" in res.text
    res = desk.call(ctx, "job_repair_undo", {"repair_id": rid})
    assert res.status == "ok", res.text
    assert h.db.one("SELECT status FROM job WHERE job_id=?", (jid,))["status"] == "active"
    other = CallContext("shelly", "work", P, "shelly", "chat", None, None)
    assert desk.call(other, "job_repair_list", {}).status == "refused"


def test_preview_job_repair_writes_the_proposal_and_applies_nothing(h, monkeypatch, capsys):
    from agent_harbor import cli

    jid = make_job(h)
    snap = JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,)))
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    assert cli.main(["awareness", "preview", "--scope", SC, "job_repair", "--job", str(jid)]) == 0
    assert "queued preview job_repair" in capsys.readouterr().out
    c = register(h)
    run_step(h, c, monkeypatch, DROP)
    files = list((h.cfg.logs_dir / "preview").glob("job_repair-*.txt"))
    assert len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
    body = files[0].read_text()
    assert '"duplicate_of": "feature:today_summary"' in body and '"level": "tell"' in body
    assert repairs(h, jid) == [] and lines(h) == []
    assert JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))) == snap
    assert h.db.one("SELECT kind FROM engine_usage")["kind"] == "job_repair"


def test_no_haiku_for_the_diagnosis_step():
    assert M.model_for("job_repair") == "sonnet"
    assert M.check_lease_model("haiku", "job_repair") == "sonnet"
    assert M.model_for("job_repair", {"models.job_repair": "opus"}) == "opus"


def test_a_job_whose_schedule_cannot_be_read_reaches_the_repair_hook(h):
    jid = make_job(h)
    with h.db.tx() as c:
        c.execute(
            "UPDATE job SET schedule='whenever', next_run_at=? WHERE job_id=?", ("2026-10-25T00:00:00Z", jid)
        )
    eng = Engine(EngineStore(h.db), h.cfg.home / "maint", handlers={"run": h.service.web.run_handler})
    eng.tick()
    assert h.db.one("SELECT status FROM job WHERE job_id=?", (jid,))["status"] == "failing"
    (row,) = repairs(h, jid)
    assert row["trigger_kind"] == "run_failed" and row["status"] == "proposed"


# ---- review r1 (0117 fix pass) ---------------------------------------------------------------------


def test_r1_sf2_apply_after_another_failure_is_not_stale_and_undo_restores_apply_time_state(h):
    import asyncio

    jid = make_job(h, creator="owner", title="My morning note")
    r = JR.diagnose(h.db, P, SC, jid)
    deliver(h, r.data["repair_id"], DROP)
    (card,) = lines(h)
    # the scheduler runs again before he taps: counters and slots move, nothing he would notice
    with h.db.tx() as c:
        c.execute(
            "UPDATE job SET consecutive_failures=3, status='failing', next_slot='2030-01-01T07:32:00Z',"
            " next_run_at='2030-01-01T07:32:00Z' WHERE job_id=?",
            (jid,),
        )
    moved = JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,)))
    asyncio.run(h.gw.handle_update(callback(h, btn(card["reply_markup"], "Apply"))))
    row = JR._row(h.db, r.data["repair_id"])
    assert row["status"] == "applied" and json.loads(row["before_json"]) == moved
    assert JR.undo(h.db, P, SC, row["repair_id"]).ok
    assert JR.snapshot(h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))) == moved


def test_r1_sf2_a_real_change_to_the_job_is_still_stale(h):
    import asyncio

    jid = make_job(h, creator="owner", title="My morning note")
    r = JR.diagnose(h.db, P, SC, jid)
    deliver(h, r.data["repair_id"], DROP)
    (card,) = lines(h)
    with h.db.tx() as c:
        c.execute("UPDATE job SET title='Renamed by him' WHERE job_id=?", (jid,))
    asyncio.run(h.gw.handle_update(callback(h, btn(card["reply_markup"], "Apply"))))
    assert JR._row(h.db, r.data["repair_id"])["status"] == "refused"
    assert h.db.one("SELECT status FROM job WHERE job_id=?", (jid,))["status"] == "active"


def test_r1_sf3_nested_send_keys_are_refused_and_a_brief_that_now_sends_is_asked(h):
    jid = make_job(h)
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    with pytest.raises(JR.Refused, match="send mail or texts"):
        JR.validate(
            h.db,
            job,
            {
                "action": "fix_config",
                "patch": {
                    "config": {"source": "web", "url": "https://e.com", "preferences": {"send_mail": True}}
                },
            },
        )
    r = JR.diagnose(h.db, P, SC, jid)
    deliver(
        h,
        r.data["repair_id"],
        {
            "action": "fix_config",
            "patch": {
                "brief": "Send an email to the teacher with the news.",
                "config": {"source": "web", "url": "https://example.com/news"},
            },
            "reason": "x",
        },
    )
    row = JR._row(h.db, r.data["repair_id"])
    assert row["status"] == "asked" and "it sends mail or texts" in lines(h)[-1]["text"]
    assert h.db.one("SELECT brief FROM job WHERE job_id=?", (jid,))["brief"] == ""


def _fail_diagnosis(h, repair_id: int, why: str = "session failed (timeout)") -> None:
    """A diagnosis that ended without an answer (session error, timeout, memory gate...)."""
    row = JR._row(h.db, repair_id)
    spec = {"args": {"job": str(row["job_id"]), "repair": str(repair_id)}, "person": P, "scope": SC}
    JR.preview_delivered(h.service, spec, {"error": why}, False, {"text": "", "model_run": True})
    assert json.loads(JR._row(h.db, repair_id)["diagnosis"])["outcome"] == "diagnosis_failed"


def test_failed_diagnosis_with_unchanged_error_is_not_retried_and_counts_toward_pause(h):
    """Task 0143f loop detection: a failed diagnosis is not repeated while the job's error signature
    is unchanged; two failed diagnoses with no change in between pause the job (no count cap)."""
    jid = make_job(h, config={"source": "web", "url": "https://example.com/a"}, schedule="cron 0 8 * * *")
    fail_run(h, jid, "fetch failed: 404 at 2026-11-16T08:00:01Z")
    (r1,) = repairs(h, jid)
    _fail_diagnosis(h, r1["repair_id"])
    # same error (numbers/timestamps differ only): no new model diagnosis, not paused yet
    fail_run(h, jid, "fetch failed: 404 at 2026-11-17T08:00:03Z")
    assert len(repairs(h, jid)) == 1
    assert json.loads(JR._row(h.db, r1["repair_id"])["diagnosis"])["no_progress"] is True
    assert JR.failed_repairs(h.db, jid) == 1
    assert not JR.diagnose(h.db, P, SC, jid, trigger="run_failed").ok
    # the error changed: that is progress, a new diagnosis starts
    fail_run(h, jid, "fetch failed: TLS handshake error")
    rows = repairs(h, jid)
    assert len(rows) == 2 and rows[1]["status"] == "proposed"
    _fail_diagnosis(h, rows[1]["repair_id"], "memory gate: not enough RAM")
    fail_run(h, jid, "fetch failed: TLS handshake error")  # unchanged again: second no-progress
    rows = repairs(h, jid)
    assert rows[-1]["action"] == "pause" and rows[-1]["status"] == "applied"
    assert h.db.one("SELECT status FROM job WHERE job_id=?", (jid,))["status"] == "paused"


def test_answered_diagnosis_ends_the_failed_diagnosis_run(h):
    jid = make_job(h, config={"source": "web", "url": "https://example.com/a"}, schedule="cron 0 8 * * *")
    fail_run(h, jid, "fetch failed: 404")
    (r1,) = repairs(h, jid)
    _fail_diagnosis(h, r1["repair_id"])
    fail_run(h, jid, "fetch failed: 404")
    assert JR.failed_repairs(h.db, jid) == 1
    # a manual request is a fresh look: allowed, and an answer is progress
    r = JR.diagnose(h.db, P, SC, jid, trigger="manual")
    assert r.ok
    deliver(h, r.data["repair_id"], DROP)
    assert JR.failed_repairs(h.db, jid) == 0
