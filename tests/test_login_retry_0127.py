"""Task 0127: the real error of a failed `claude -p` run (fix 1), Claude login outages (fix 2),
jobs that stop after repeated failures (fix 3), agents closing incidents themselves (fix 4).

Background: with an expired OAuth login, `claude -p` answers is_error with subtype "success" and
the reason only in `result`."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness

from agent_harbor import claude_result as CR
from agent_harbor import failures as F
from agent_harbor import incidents as I
from agent_harbor import login_outage as L
from agent_harbor import messages_watch as MW
from agent_harbor.awareness import switches as SW
from agent_harbor.engine import triage as T
from agent_harbor.engine.act import CallContext
from agent_harbor.engine.store import EngineStore

OAUTH = "Failed to authenticate: OAuth session expired and could not be refreshed"
LOGIN_JSON = {"type": "result", "subtype": "success", "is_error": True, "result": OAUTH}


@pytest.fixture(autouse=True)
def _switches(tmp_path):
    sw = tmp_path / "awareness.json"
    sw.write_text("{}")
    sw.chmod(0o600)
    SW.set_path(sw)
    yield sw
    SW.set_path(None)
    F.clear_runtime_handlers()


def _person(h: Harness) -> None:
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO profile_person (person, telegram_user_id, created_at) VALUES ('owner', ?, ?)",
            (AUTH, h.db.now()),
        )


def _conv(h: Harness) -> int:
    return int(h.db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"])


def _texts(h: Harness) -> list[str]:
    return [r["text"] for r in h.db.query("SELECT text FROM outbound_message ORDER BY id")]


def _job(h: Harness, *, kind="watch", title="Mail watcher", config=None, status="active") -> int:
    now = h.db.now()
    with h.db.tx() as c:
        return int(
            c.execute(
                "INSERT INTO job (caller, scope, owner, creator, kind, title, schedule, tz, anchor_at,"
                " config, status, created_at, updated_at) VALUES ('shelly', 'personal:owner',"
                " 'owner', 'owner', ?, ?, 'every 30m', 'UTC', ?, ?, ?, ?, ?)",
                (kind, title, now, json.dumps(config or {"source": "mail"}), status, now, now),
            ).lastrowid
        )


def _run(h: Harness, jid: int, n: int = 0) -> int:
    slot = (h.clock() + timedelta(minutes=n)).isoformat()
    with h.db.tx() as c:
        return int(
            c.execute(
                "INSERT INTO job_run (job_id, caller, scope, owner, slot, state, fired_at) VALUES"
                " (?, 'shelly', 'personal:owner', 'owner', ?, 'dispatched', ?)",
                (jid, slot, h.db.now()),
            ).lastrowid
        )


def _status(h: Harness, jid: int):
    r = h.db.one("SELECT status, consecutive_failures FROM job WHERE job_id=?", (jid,))
    return r["status"], r["consecutive_failures"]


def _fail_chat(h: Harness, mini, error: str):
    h.db.create_task(_conv(h), "what is on my calendar", "mini-worker")
    lease = mini.post("/v1/lease/next").json()["task"]
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "failed", "error": error},
    )
    assert r.status_code == 200, r.text


def _ok_chat(h: Harness, mini, **extra):
    h.db.create_task(_conv(h), "hello", "mini-worker")
    lease = mini.post("/v1/lease/next").json()["task"]
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": "hi", **extra},
    )
    assert r.status_code == 200, r.text


# ---- fix 1: the real error -------------------------------------------------------------------------


def test_session_error_keeps_the_result_text_and_masks_secrets():
    msg = CR.session_error("texts triage session", LOGIN_JSON, 0, "")
    assert msg == f"texts triage session failed (success): {OAUTH}"
    leaky = {
        "is_error": True,
        "subtype": "success",
        "result": "bad key sk-ant-" + "a" * 30 + " Bearer abcdefghijk",
    }
    out = CR.session_error("x", leaky, 0, "")
    assert "sk-ant-" not in out and "abcdefghijk" not in out and CR.REDACTED in out
    assert len(CR.session_error("x", {"is_error": True, "result": "y" * 5000}, 0, "")) < 400
    assert (
        CR.session_error("x", None, 1, "line1\nboom at the end")
        == "x failed (exit 1): line1 | boom at the end"
    )


@pytest.mark.parametrize(
    "text, login",
    [
        (f"texts triage session failed (success): {OAUTH}", True),
        ("claude run failed (success): Not logged in · Please run /login", True),
        ("cloud run failed (success): Invalid API key · Fix external API key", True),
        ("login failed: session failed (success): Failed to authenticate", True),
        (OAUTH, False),  # Claude's words without Claude's prefix: another program's text
        ("task 401 failed: boom", False),
        ("Automation: not_authorized for Mail", False),
        ("approval rejected by Owner", False),
        ("timed out after 900s", False),
    ],
)
def test_login_detection(text, login):
    assert CR.is_login_error(text) is login
    assert CR.is_login_error(OAUTH, from_claude=True)  # a Claude run report (error subtype set)


# review r1: other systems' logins never read as Claude's (they opened outages and paused jobs)
@pytest.mark.parametrize(
    "text",
    [
        "act failed: the store site said: Your session has expired, please sign in",
        "browser: session expired",
        "harbor-mail: IMAP authentication failed",
        "transcribe answered status 401",
        "httpx.HTTPStatusError: Client error '401 Unauthorized' for url 'https://x'",
        "Expected OAuth 2 access token, login cookie or other valid authentication credential",
        "MCP server gmail: needs OAuth",
        "weather: http 401",
        "claude run failed (success): the store site said your session has expired",
    ],
)
def test_other_systems_logins_are_not_login_expired(tmp_path, text):
    assert F.classify({"error_text": text}) is not F.CauseClass.LOGIN_EXPIRED
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    _fail_chat(h, mini, text)
    assert h.db.query("SELECT * FROM login_outage") == []


def test_email_and_texts_triage_raise_with_the_real_text(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_harbor import messages as M
    from agent_harbor.worker import engine_email as EE

    monkeypatch.setattr(EE, "_invoke_triage", lambda *a, **k: (0, json.dumps(LOGIN_JSON), ""))
    with pytest.raises(T.TriageError) as e1:
        EE.run_triage(
            [], claude_bin="claude", work_root=tmp_path / "w", today="2026-11-03", tz="UTC", prompt="p"
        )
    assert OAUTH in str(e1.value) and "(success)" in str(e1.value)
    from agent_harbor.connectors import messages_store as MS

    monkeypatch.setattr(MS, "_in_coordinator", lambda: False)  # this test is the worker side
    cfg = SimpleNamespace(claude_bin="claude")
    with pytest.raises(T.TriageError) as e2:
        M.run_session(
            cfg,
            "p",
            {"t1"},
            None,
            model="sonnet",
            timeout_s=5,
            tick=lambda: True,
            work_root=tmp_path / "w2",
        )
    assert f"texts triage session failed (success): {OAUTH}" == str(e2.value)


def test_chat_runner_error_carries_the_cleaned_result(tmp_path, monkeypatch):
    from agent_harbor.worker import runner_claude as RC

    data = {**LOGIN_JSON, "session_id": "s1"}
    err = CR.session_error("claude run", {**data, "is_error": True}, 0, None)
    assert err.startswith("claude run failed (success): Failed to authenticate")
    # the record's short error keeps the prefix only for the generic classes (no model text)
    assert F.short_error({"error_text": err}) == err  # review r1: the real reason stays
    assert F.short_error({"error_text": "claude reported an error (x): the reply"}) == (
        "claude reported an error (x)"
    )
    assert RC  # imported: the runner uses the same helper


# ---- fix 2: the class and the outage ---------------------------------------------------------------


@pytest.mark.parametrize(
    "rec, cls",
    [
        (
            {"error_text": f"triage: TriageError: texts triage session failed (success): {OAUTH}"},
            "login_expired",
        ),
        ({"error_text": "claude run failed (success): Not logged in · Please run /login"}, "login_expired"),
        ({"error_text": "", "last_message": "Invalid API key · Please run /login"}, "unknown"),  # model text
        ({"error_text": OAUTH, "error_subtype": "success"}, "login_expired"),  # a Claude run report
        ({"error_text": "TriageError: boom"}, "bug"),
        ({"error_text": "task 401 timed out"}, "transient"),
    ],
)
def test_classifier_login_before_bug(rec, cls):
    assert F.classify(rec).value == cls
    assert F.CAUSE_WORDS["login_expired"].startswith("Claude is logged out")


def test_login_failure_one_alert_pauses_claude_jobs_and_recovery_resumes(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    mail = _job(h, title="Mail watcher")
    texts = _job(h, title="Text messages watcher", config={"source": "messages", "awareness": True})
    rem = _job(h, kind="remind", title="Call mom", config={})
    observer = _job(h, title="Reminders observer", config={"source": "reminders"})
    mine = _job(h, title="Paused by him", status="paused")
    _fail_chat(h, mini, f"claude run failed (success): {OAUTH}")
    (rec,) = h.db.query("SELECT * FROM run_failure")
    assert rec["cause_class"] == "login_expired" and OAUTH in rec["error_text"]
    out = h.db.query("SELECT * FROM login_outage")
    assert len(out) == 1 and out[0]["agent_id"] == "mini-worker" and out[0]["alerted_at"]
    assert _status(h, mail)[0] == _status(h, texts)[0] == "paused"
    assert _status(h, rem)[0] == _status(h, observer)[0] == "active"
    alerts = [t for t in _texts(h) if "Claude is logged out on the Mac mini" in t and "Paused until" in t]
    assert len(alerts) == 1
    a = alerts[0]
    assert "`ssh mini`" in a and "/login" in a and f"Mail watcher (job {mail})" in a
    assert f"Text messages watcher (job {texts})" in a and OAUTH[:30] in a
    # the chat line of the failed run says what it is (not "a bug", not "could not place")
    assert any("Claude is logged out on the Mac mini, so this did not run" in t for t in _texts(h))
    # a second failure joins the outage: no second alert, counted
    _fail_chat(h, mini, f"claude run failed (success): {OAUTH}")
    assert len([t for t in _texts(h) if "Paused until" in t]) == 1
    assert h.db.one("SELECT failures FROM login_outage")["failures"] == 2
    # a run without a model call (no turns, no cost) does not end it
    _ok_chat(h, mini)
    assert L.open_outage(h.db, "mini-worker") is not None
    # the first real model run does: exactly the paused jobs come back, counter 0, one line
    with h.db.tx() as c:
        c.execute("UPDATE job SET consecutive_failures=2 WHERE job_id=?", (mail,))
    _ok_chat(h, mini, num_turns=2, cost_usd=0.01)
    assert L.open_outage(h.db, "mini-worker") is None
    assert _status(h, mail) == ("active", 0) and _status(h, texts)[0] == "active"
    assert _status(h, mine)[0] == "paused"  # his own pause is never undone
    back = [t for t in _texts(h) if "Claude login works again on the Mac mini" in t]
    assert len(back) == 1 and f"Mail watcher (job {mail})" in back[0]


def test_job_run_login_failure_is_the_mini_and_job_repair_stands_down(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    seen = []
    from agent_harbor import job_repair

    orig = job_repair.diagnose
    job_repair.diagnose = lambda *a, **k: seen.append(a) or orig(*a, **k)
    try:
        jid = _job(h, title="Text messages watcher", config={"source": "messages", "awareness": True})
        for n in range(3):
            EngineStore(h.db).finish_run(
                _run(h, jid, n), False, f"triage: TriageError: texts triage session failed (success): {OAUTH}"
            )
    finally:
        job_repair.diagnose = orig
    assert seen == []  # no repair session while Claude is logged out
    (o,) = h.db.query("SELECT * FROM login_outage")
    assert o["agent_id"] == "mini-worker" and json.loads(o["paused_jobs"]) == [jid]
    assert len([t for t in _texts(h) if "Claude is logged out" in t]) == 1
    assert not [t for t in _texts(h) if "stopped after" in t]  # login: the outage line only


def test_probe_queued_while_logged_out_and_its_success_recovers(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    jid = _job(h)
    L.report_failure(h.db, "mini-worker", OAUTH)
    assert L.probe_tick(h.service) == []  # just opened: not due yet
    h.clock.advance(L.PROBE_EVERY_S + 1)
    (tid,) = L.probe_tick(h.service)
    assert L.probe_tick(h.service) == []  # one open probe at a time
    t = h.db.task(tid)
    spec = json.loads(t["prompt"])
    assert spec["awareness_preview"] == "login_check" and spec["deliver"] == "telegram"
    L.preview_delivered(h.service, spec, {"task_id": tid}, True, {"text": "login failed: " + OAUTH})
    assert L.open_outage(h.db, "mini-worker") is not None
    L.preview_delivered(h.service, spec, {"task_id": tid}, True, {"text": L.PROBE_OK})
    assert L.open_outage(h.db, "mini-worker") is None and _status(h, jid)[0] == "active"


def test_probe_worker_side(monkeypatch):
    def fail(*a, **k):
        raise RuntimeError(f"session failed (success): {OAUTH}")

    monkeypatch.setattr(L, "SESSION", fail)
    out = L.preview_run(None, {"model": "sonnet", "budget": {"model_ok": True}})
    assert out["text"].startswith("login failed: ") and OAUTH in out["text"] and not out["model_run"]
    monkeypatch.setattr(L, "SESSION", lambda *a, **k: ({"ok": True}, 0.004))
    out = L.preview_run(None, {"model": "haiku", "budget": {"model_ok": True}})
    assert out["text"] == L.PROBE_OK and out["model_run"] and out["model"] != "haiku"
    # task 0143b: no budget gate; the probe runs whatever the lease's budget field says
    assert L.preview_run(None, {"budget": {"model_ok": False}})["text"] == L.PROBE_OK


def test_macbook_outage_pauses_nothing_and_names_the_macbook(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    jid = _job(h)
    L.report_failure(h.db, "macbook-worker", "Not logged in · Please run /login")
    assert _status(h, jid)[0] == "active"
    (t,) = [t for t in _texts(h) if "logged out" in t]
    assert "on the MacBook" in t and "No jobs were paused" in t


# ---- fix 3: stop endless retries -------------------------------------------------------------------


def test_failing_messages_job_no_longer_fires_and_quiet_runs_keep_the_count(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    jid = MW.create_job(h.db, caller="shelly", scope="personal:owner", owner="owner", tz="UTC")
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    store = EngineStore(h.db)
    # failed, quiet, failed, quiet, failed: the old code reset the count on every quiet run
    for n, ok in enumerate((False, True, False, True, False)):
        rid = _run(h, jid, n)
        et = {"job_id": jid, "run_id": rid}
        rep = {"retry": "batch window"} if ok else {}
        MW.record(h.service, et, ok, rep, None if ok else "triage: TriageError: boom")
    assert _status(h, jid) == ("failing", 3)
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    assert MW.fire(h.service, job, h.clock()) is None  # stopped: no more runs every 3 minutes
    stopped = [t for t in _texts(h) if "stopped after 3 failed runs" in t]
    assert len(stopped) == 1 and f"/job {jid} resume" in stopped[0] and "TriageError: boom" in stopped[0]
    # a real triage success resets it; resuming (= /job resume) fires again
    store.set_status(jid, "active", "owner")
    assert _status(h, jid) == ("active", 0)
    assert MW.fire(h.service, h.db.one("SELECT * FROM job WHERE job_id=?", (jid,)), h.clock()) is not None


def test_real_success_resets_and_engine_jobs_stop_at_the_same_threshold(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    jid = _job(h)
    store = EngineStore(h.db)
    store.finish_run(_run(h, jid, 0), False, "boom")
    store.finish_run(_run(h, jid, 1), True)
    assert _status(h, jid) == ("active", 0)
    for n in range(2, 5):
        store.finish_run(_run(h, jid, n), False, "ValueError: no page")
    assert _status(h, jid)[0] == "failing"
    assert store.due_jobs(h.clock() + timedelta(days=1)) == []
    assert len([t for t in _texts(h) if f"Job {jid} (Mail watcher) stopped" in t]) == 1


def test_recovery_resumes_a_job_a_login_failure_stopped_earlier(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    jid = _job(h, status="failing")
    rid = _run(h, jid)
    with h.db.tx() as c:
        c.execute(
            "UPDATE job_run SET state='failed', error=? WHERE run_id=?",
            (f"triage: TriageError: triage session failed (success): {OAUTH}", rid),
        )
    L.report_failure(h.db, "mini-worker", OAUTH)
    assert L.recover(h.db, "mini-worker", "cli:owner")
    assert _status(h, jid) == ("active", 0)


# ---- fix 4: agents close incidents -----------------------------------------------------------------


def _incident(h: Harness) -> int:
    iid = I.record_event(
        h.db,
        I.harbor_event("mediaapp", "alert", "warning", "MediaApp down", "web page does not answer", "k1"),
    )
    h.clock.advance(I.AGENT_CLOSE_QUIET_S + 60)
    return iid


def test_agent_close_needs_evidence_and_tells_him_in_the_selfheal_topic(tmp_path):
    h = Harness(tmp_path)
    iid = _incident(h)
    assert not I.agent_close(h.db, iid, "shelly", "", "fixed")[0]
    ok, why = I.agent_close(h.db, iid, "shelly", "fixed", "restarted")
    assert not ok and "evidence" in why
    ok, text = I.agent_close(
        h.db, iid, "shelly", "curl :8765 answers 200, memory 75 MB", "MediaApp restarted"
    )
    assert ok and text == f"closed #{iid}: MediaApp restarted"
    inc = I.incident(h.db, iid)
    assert inc["status"] == "resolved" and inc["resolved_by"] == "agent:shelly"
    assert "closed by Shelly: MediaApp restarted. Checked: curl :8765" in inc["followup"]
    assert "by Shelly" in I.status_line(inc)
    a = h.db.one("SELECT * FROM audit_event WHERE operation='incident.resolve'")
    assert a["actor"] == "agent:shelly" and "curl :8765" in a["metadata"]
    assert not I.agent_close(h.db, iid, "shelly", "curl :8765 answers 200", "again")[0]  # already resolved


def test_agent_close_refused_while_the_alert_still_fires(tmp_path):
    h = Harness(tmp_path)
    iid = I.record_event(h.db, I.harbor_event("disk", "alert", "warning", "Disk", "low", "d1"))
    ok, why = I.agent_close(h.db, iid, "shelly", "df -h shows 40 GB free now", "cleaned")
    assert not ok and "alerted 1 min ago" in why and I.incident(h.db, iid)["status"] == "open"


def test_incident_close_engine_op(tmp_path):
    h = Harness(tmp_path)
    iid = _incident(h)
    desk = h.service.engine_desk
    sh = int(h.db.conversation_for(AUTH, 77, I.TOPIC_KEY, I.TOPIC_NAME, "mini-worker")["conversation_id"])
    ctx = CallContext("shelly", "personal:owner", "owner", "shelly", "chat", None, sh)
    listed = desk.call(ctx, "incident_list", {})
    assert listed.status == "ok" and [r["incident_id"] for r in listed.data["incidents"]] == [iid]
    bad = desk.call(ctx, "incident_close", {"id": iid, "evidence": "short", "reason": "ok"})
    assert bad.status == "refused" and I.incident(h.db, iid)["status"] == "open"
    res = desk.call(
        ctx,
        "incident_close",
        {"id": iid, "evidence": "launchctl shows it running, port answers", "reason": "back up"},
    )
    assert res.status == "ok" and res.text == f"closed #{iid}: back up"
    assert I.incident(h.db, iid)["resolved_by"] == "agent:shelly"
    stranger = CallContext("stranger", "personal:owner", "owner", "stranger", "chat", None, None)
    assert desk.call(stranger, "incident_list", {}).status == "refused"
    fam = CallContext("shelly", "family:shared", "owner", "shelly", "chat", None, None)
    assert desk.call(fam, "incident_list", {}).status == "refused"


def test_agent_rules_say_close_it_yourself_never_you_can_close():
    rules = I.SELFHEAL_RULES
    assert "incident_close" in rules and "closed #N: reason" in rules
    assert "Never tell him he can close" in rules
    assert "do not close by themselves" in rules and "after 24 h" in rules
    pre = I.selfheal_preamble([], "")
    assert "incident_close" in pre
    doc = Path(I.__file__).read_text()
    assert "An active incident not seen for 24 h is closed as stale" not in doc


def test_owner_cli_guard_is_unchanged(tmp_path, monkeypatch, capsys):
    from agent_harbor import cli

    monkeypatch.setenv("CLAUDECODE", "1")
    rc = cli.main(["incidents", "resolve", "1", "--reason", "x"])
    assert rc == 3 and "owner only" in capsys.readouterr().out


def test_migration_0051_accepts_login_expired(tmp_path):
    h = Harness(tmp_path)
    r = F.record(
        h.db,
        person="owner",
        scope="personal:owner",
        caller="shelly",
        owner="owner",
        origin="chat",
        error_text=f"claude run failed (success): {OAUTH}",
    )
    assert r.ok and h.db.one("SELECT cause_class FROM run_failure")["cause_class"] == "login_expired"
    with pytest.raises(sqlite3.IntegrityError):  # one open outage per machine
        with h.db.tx() as c:
            c.execute(
                "INSERT INTO login_outage (agent_id, started_at, last_failure_at, created_at, updated_at)"
                " VALUES ('mini-worker','a','a','a','a'), ('mini-worker','b','b','b','b')"
            )


def test_migration_0051_rollback_sql_runs(tmp_path):
    from agent_harbor.db import repository as R

    h = Harness(tmp_path)
    jid = _job(h)
    L.report_failure(h.db, "mini-worker", OAUTH)
    assert _status(h, jid)[0] == "paused"
    sql = next(s for v, _, s in R.migration_files() if v == 51)
    block = sql[sql.index("-- Rollback") : sql.index("-- The wider")].splitlines()[2:]
    stmt = "\n".join(line[3:] for line in block if line.startswith("--  "))
    h.db.conn.executescript(stmt)
    assert _status(h, jid) == ("active", 0)
    assert 51 not in {r[0] for r in h.db.query("SELECT version FROM schema_migration")}  # 0130: 52+ stay
    assert h.db.one("SELECT name FROM sqlite_master WHERE name='login_outage'") is None


# ---- review r1 ---------------------------------------------------------------------------------------


def test_replan_tells_login_once_and_never_diagnoses(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    _fail_chat(h, mini, f"claude run failed (success): {OAUTH}")
    (rec,) = h.db.query("SELECT * FROM run_failure")
    assert (rec["next_action"], rec["status"], rec["diagnosis_task_id"]) == ("tell", "gave_up", None)
    assert h.db.one("SELECT COUNT(*) AS n FROM task WHERE capability_class='awareness_preview'")["n"] == 0
    lines = [t for t in _texts(h) if "logged out" in t or "Checking why" in t]
    assert len(lines) == 2  # the chat line and the one outage alert, nothing more


def test_transient_failures_never_stop_a_job_and_a_quiet_run_resets(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    jid = MW.create_job(h.db, caller="shelly", scope="personal:owner", owner="owner", tz="UTC")
    store = EngineStore(h.db)
    for n in range(5):
        store.finish_run(_run(h, jid, n), False, "chat.db read timed out: 30s")
    assert _status(h, jid) == ("active", 0)
    for n, ok in enumerate((False, False, True), start=10):
        rid = _run(h, jid, n)
        MW.record(
            h.service,
            {"job_id": jid, "run_id": rid},
            ok,
            {"texts": [], "cursor": None},
            None if ok else "boom",
        )
    assert _status(h, jid) == ("active", 0)  # a quiet good run (nothing new) is a success


def test_no_new_outage_right_after_a_passing_probe(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    L.report_failure(h.db, "mini-worker", OAUTH)
    h.clock.advance(60)
    with h.db.tx() as c:
        tid = h.db.create_task(_conv(h), "{}", "mini-worker")
    L.preview_delivered(h.service, {}, {"task_id": tid}, True, {"text": L.PROBE_OK})
    assert L.open_outage(h.db, "mini-worker") is None
    h.clock.advance(10 * 60)
    assert L.report_failure(h.db, "mini-worker", OAUTH) is None
    h.clock.advance(L.COOLDOWN_S)
    assert L.report_failure(h.db, "mini-worker", OAUTH) is not None
    del c


def test_alert_retried_when_it_could_not_be_queued(tmp_path):
    h = Harness(tmp_path)  # no person yet: nowhere to post
    L.report_failure(h.db, "mini-worker", OAUTH)
    assert h.db.one("SELECT alerted_at FROM login_outage")["alerted_at"] is None
    _person(h)
    L.probe_tick(h.service)
    assert h.db.one("SELECT alerted_at FROM login_outage")["alerted_at"]
    assert len([t for t in _texts(h) if "Claude is logged out" in t]) == 1


def test_recovery_keeps_his_own_pause_and_ignores_runs_started_before(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    a, b = _job(h, title="A"), _job(h, title="B")
    # a run leased before the outage
    h.db.create_task(_conv(h), "long one", "mini-worker")
    old = mini.post("/v1/lease/next").json()["task"]
    h.clock.advance(60)
    L.report_failure(h.db, "mini-worker", OAUTH)
    EngineStore(h.db).set_status(b, "paused", "owner")  # he pauses B himself during the outage
    r = mini.post(
        f"/v1/executions/{old['execution_id']}/complete",
        json={"fencing_token": old["fencing_token"], "status": "completed", "result": "x", "num_turns": 3},
    )
    assert r.status_code == 200 and L.open_outage(h.db, "mini-worker") is not None
    h.clock.advance(60)
    _ok_chat(h, mini, num_turns=2)
    assert L.open_outage(h.db, "mini-worker") is None
    assert _status(h, a)[0] == "active" and _status(h, b)[0] == "paused"


def test_resumed_overdue_jobs_are_staggered(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    ids = [_job(h, title=f"J{i}") for i in range(3)]
    with h.db.tx() as c:
        c.execute("UPDATE job SET next_run_at=?", (h.db.now(),))
    L.report_failure(h.db, "mini-worker", OAUTH)
    h.clock.advance(3600)
    L.recover(h.db, "mini-worker", "cli:owner")
    times = sorted(h.db.one("SELECT next_run_at FROM job WHERE job_id=?", (j,))["next_run_at"] for j in ids)
    assert len(set(times)) == 3 and all(t > h.db.now() for t in times)


def test_agent_close_gates_cap_critical_and_context(tmp_path):
    h = Harness(tmp_path)
    desk = h.service.engine_desk
    sh = int(h.db.conversation_for(AUTH, 77, I.TOPIC_KEY, I.TOPIC_NAME, "mini-worker")["conversation_id"])
    mail = int(h.db.conversation_for(AUTH, 5, "matters", "Matters", "mini-worker")["conversation_id"])
    ids = [
        I.record_event(h.db, I.harbor_event(f"svc{i}", "alert", "warning", f"S{i}", "down", f"k{i}"))
        for i in range(7)
    ]
    crit = I.record_event(h.db, I.harbor_event("disk", "alert", "critical", "Disk full", "0 B", "kc"))
    h.clock.advance(60)
    ok, why = I.agent_close(h.db, ids[0], "shelly", "curl answers 200 since 12:01", "back up")
    assert not ok and "every 20 min" in why  # one selfheal interval has not passed
    h.clock.advance(I.AGENT_CLOSE_QUIET_S)

    def close(iid, conv):
        ctx = CallContext("shelly", "personal:owner", "owner", "shelly", "chat", None, conv)
        return desk.call(
            ctx,
            "incident_close",
            {"id": iid, "evidence": "curl answers 200 since 12:01", "reason": "back up"},
        )

    assert (
        "only from the Selfheal topic" in close(ids[0], mail).text
    )  # a mail/texts chat never closes incidents
    assert "only from the Selfheal topic" in close(ids[0], None).text
    own = int(
        h.db.conversation_for(AUTH, 99, f"{I.THREAD_PREFIX}{ids[1]}", "Incident", "mini-worker")[
            "conversation_id"
        ]
    )
    assert "only from the Selfheal topic" in close(ids[0], own).text  # another incident's thread
    assert close(ids[1], own).status == "ok"
    for i in ids[2:6]:
        assert close(i, sh).status == "ok"
    # task 0144 safety limit: 5 closes an hour by agents on their own (no task from his message)
    held = close(ids[6], sh)
    assert held.status == "refused" and "safety limit" in held.text and "check again in" in held.text
    assert I.incident(h.db, ids[6])["status"] == "open"
    h.clock.advance(3601)
    res = close(crit, sh)
    assert res.status == "needs_approval" and I.incident(h.db, crit)["status"] == "open"
    assert not I.agent_close(h.db, crit, "shelly", "df -h shows 40 GB free", "cleaned")[0]
    assert I.agent_close(h.db, crit, "shelly", "df -h shows 40 GB free", "cleaned", approved=True)[0]
