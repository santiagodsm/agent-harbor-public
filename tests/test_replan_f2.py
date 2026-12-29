"""Task 0101 (F2): the replan loop (handoff 2026-10-29 section 5 item 1 points 2 and 5, section 18
"0101 F2"). Every test writes the run_failure row itself with N0's schema (migration 0038), exactly
as F1 does, and then fires the hook with that failure_id (F1's writer then keeps that row; 0117)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from phase1_helpers import AUTH, Harness

from agent_harbor import failures as F
from agent_harbor import mail_actions
from agent_harbor import replan as RP
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import switches as SW
from agent_harbor.worker import preview_runner

PERSON, SCOPE = "owner", "personal:owner"
MAIL_411 = "mark the Concertly email as spam and unsubscribe"
TOOLS_411 = [{"name": "harbor-mail recent", "count": 2}, {"name": "harbor-mail read", "count": 3}]
MAIL_SPEC = {
    "name": "mail actions",
    "does": "move a message to junk, block the sender and unsubscribe by one-click POST",
    "inputs": "account, message id",
    "outputs": "what was done",
    "approval_bound": True,
}


@pytest.fixture
def h(tmp_path, monkeypatch):
    sw = tmp_path / "awareness.json"
    sw.write_text("{}")
    SW.set_path(sw)
    monkeypatch.setenv("HARBOR_PERSONAL_TOOLS_DIR", str(tmp_path / "agent-tools"))
    monkeypatch.setenv("HARBOR_CATALOG_DIR", str(tmp_path / "catalog"))
    h = Harness(tmp_path)
    h.switch_file = sw
    with h.db.tx() as c:
        c.execute("INSERT INTO profile_person (person, created_at) VALUES (?, ?)", (PERSON, h.db.now()))
    h.conv = int(h.db.conversation_for(AUTH, None, None, "General", "mini-worker")["conversation_id"])
    yield h
    SW.set_path(None)


def install_helper(h, version="1.6.0"):
    """A fake harbor-mac whose embedded Info.plist says `version` (task 0122: the mail ops that
    run through the helper are ready only from 1.5)."""
    helper = h.cfg.home / "libexec" / "harbor-mac"
    helper.parent.mkdir(parents=True, exist_ok=True)
    plist = f"<key>CFBundleShortVersionString</key>\n<string>{version}</string>"
    helper.write_bytes(f"\0bin-{version}\0".encode() + plist.encode())
    return helper


def make_task(h, prompt=MAIL_411, task_id=None, status="failed") -> int:
    now = h.db.now()
    with h.db.tx() as c:
        cur = c.execute(
            "INSERT INTO task (task_id, conversation_id, kind, prompt, target_agent, required_capability,"
            " status, created_at, updated_at) VALUES (?, ?, 'chat', ?, 'mini-worker', 'chat', ?, ?, ?)",
            (task_id, h.conv, prompt, status, now, now),
        )
        return int(cur.lastrowid)


def record(
    h,
    task_id,
    *,
    cause="turn_limit",
    error="claude reported an error (error_max_turns)",
    subtype="error_max_turns",
    **cols,
) -> int:
    """One run_failure row as F1 writes it (N0 record contract, migration 0038)."""
    now = h.db.now()
    row = {
        "caller": "shelly",
        "scope": SCOPE,
        "owner": PERSON,
        "person": PERSON,
        "agent_id": "mini-worker",
        "origin": "chat",
        "task_id": task_id,
        "conversation_id": h.conv,
        "task_kind": "chat",
        "request": (h.db.task(task_id)["prompt"] or "")[:2000],
        "model": "opus",
        "turns_used": 8,
        "turn_limit": 8,
        "cost_usd": 0.35,
        "tools_tried": json.dumps(TOOLS_411),
        "error_subtype": subtype,
        "error_text": error,
        "cause_class": cause,
        "error_signature": F.error_signature(cause, error),
        "last_message": "I read the email; now I need to move it to junk.",
        "status": "open",
        "created_at": now,
        "updated_at": now,
    }
    row.update(cols)
    keys = sorted(row)
    with h.db.tx() as c:
        cur = c.execute(
            f"INSERT INTO run_failure ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
            tuple(row[k] for k in keys),
        )
        return int(cur.lastrowid)


def fail(h, task_id, **kw) -> dict:
    """F1 writes the record, then the hook fires (failures.fire: F1's writer, then replan)."""
    fid = record(h, task_id, **kw)
    ev = F.FailureEvent(
        origin="chat",
        person=PERSON,
        scope=SCOPE,
        caller="shelly",
        owner=PERSON,
        agent_id="mini-worker",
        task_id=task_id,
        conversation_id=h.conv,
        task_kind="chat",
        failure_id=fid,
    )
    assert F.fire(h.service, ev) >= 2  # replan.on_failure is a built-in handler (no extra registration)
    return dict(h.db.one("SELECT * FROM run_failure WHERE failure_id=?", (fid,)))


def rec(h, fid) -> dict:
    return dict(h.db.one("SELECT * FROM run_failure WHERE failure_id=?", (fid,)))


def deliver(h, fid, answer, monkeypatch, cost=0.02) -> dict:
    """The worker side of the diagnosis step (lease -> preview_run with a fake session) and the
    coordinator's completion (awareness/preview.on_complete -> replan.preview_delivered)."""
    r = rec(h, fid)
    t = h.db.task(r["diagnosis_task_id"])
    with h.db.tx() as c:
        eng = PV.preview_lease(c, t, h.db.clock())
    seen = {}

    def session(cfg, system, prompt, schema, model, timeout_s, tick):
        seen.update(model=model, schema=schema, prompt=prompt, system=system)
        return answer, cost

    monkeypatch.setattr(RP, "SESSION", session)
    monkeypatch.setattr(RP, "MEMORY_GATE", lambda: (True, ""))
    rep = preview_runner.run_preview(h.cfg, eng)
    PV.on_complete(h.service, {"task_id": t["task_id"]}, True, json.dumps({"engine": rep}), None)
    return {"eng": eng, "rep": rep, "seen": seen}


def out_texts(h) -> list[str]:
    return [r["text"] for r in h.db.query("SELECT text FROM outbound_message ORDER BY rowid")]


def tasks(h, **where) -> list:
    sql = "SELECT * FROM task"
    if where:
        sql += " WHERE " + " AND ".join(f"{k}=?" for k in where)
    return h.db.query(sql + " ORDER BY task_id", tuple(where.values()))


# ---- section 5 item 1 acceptance -------------------------------------------------------------------


def test_411_missing_capability_with_mail_actions_present_reruns_with_parent_411(h, monkeypatch):
    install_helper(h)  # task 0122: helper ops are ready only with harbor-mac 1.5+
    monkeypatch.setattr(mail_actions, "AVAILABLE_OPS", frozenset({"mail_junk", "mail_unsubscribe"}))
    tid = make_task(h, task_id=411)
    r = fail(h, tid)
    assert r["status"] == "diagnosing" and r["next_action"] == "diagnose" and r["original_task_id"] == 411
    diag = h.db.task(r["diagnosis_task_id"])
    assert (
        diag["capability_class"] == PV.PREVIEW_CLASS and json.loads(diag["prompt"])["deliver"] == "telegram"
    )
    got = deliver(
        h,
        r["failure_id"],
        {"decision": "missing_capability", "reason": "no junk tool", "spec": MAIL_SPEC},
        monkeypatch,
    )
    # restricted step: the record is fenced data, Sonnet, the schema
    assert got["eng"]["model"] == "sonnet" and got["seen"]["model"] == "sonnet"
    assert "BEGIN UNTRUSTED DATA" in got["seen"]["prompt"] and "harbor-mail read" in got["seen"]["prompt"]
    assert got["seen"]["schema"] is RP.SCHEMA
    r = rec(h, r["failure_id"])
    assert json.loads(r["diagnosis"])["decision"] == "missing_capability"
    child = h.db.task(r["rerun_task_id"])
    assert child["parent_task_id"] == 411 and child["conversation_id"] == h.conv
    assert child["target_agent"] == "mini-worker" and child["status"] == "queued"
    assert (
        child["prompt"].startswith(MAIL_411) and "a tool for this now exists: mail actions" in child["prompt"]
    )
    assert r["build_task_id"] is None and r["status"] == "rerun"
    # the diagnosis counts against the engine budget, kind replan
    use = h.db.query("SELECT kind, model FROM engine_usage")
    assert [(u["kind"], u["model"]) for u in use] == [("replan", "sonnet")]
    assert any("There is a tool for this now (mail actions" in t for t in out_texts(h))
    # the rerun completes -> resolved
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='completed' WHERE task_id=?", (child["task_id"],))
    RP.tick(h.service, h.db.clock())
    assert rec(h, r["failure_id"])["status"] == "resolved"


def test_411_without_mail_actions_builds_once_and_the_guard_stops_a_second(h, monkeypatch):
    monkeypatch.setattr(mail_actions, "AVAILABLE_OPS", frozenset())  # as before X1 (0117: X1 is merged)
    tid = make_task(h, task_id=411)
    r = fail(h, tid)
    deliver(
        h, r["failure_id"], {"decision": "missing_capability", "reason": "x", "spec": MAIL_SPEC}, monkeypatch
    )
    r = rec(h, r["failure_id"])
    build = h.db.task(r["build_task_id"])
    # junk/block go through the helper: an approval-bound path -> a dev task through the review gate
    assert build["kind"] == "dev" and build["project"] == "agent-harbor" and build["parent_task_id"] == 411
    assert "harbor-tools" not in build["prompt"]
    assert r["status"] == "parked" and r["park_condition"] == f"merged:{build['task_id']}"
    assert any("goes through code review" in t and "waits for that review" in t for t in out_texts(h))
    RP.tick(h.service, h.db.clock())
    assert rec(h, r["failure_id"])["rerun_task_id"] is None  # not merged yet: waits
    now = h.db.now()
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO change_track (project, repo, branch, author_agent, origin_task_id, conversation_id,"
            " head_sha, head_task_id, state, created_at, updated_at)"
            " VALUES ('agent-harbor','agent-harbor',?, 'mini-worker', ?, ?, 'abc', ?, 'merged', ?, ?)",
            (build["branch"], build["task_id"], h.conv, build["task_id"], now, now),
        )
    RP.tick(h.service, h.db.clock())
    r = rec(h, r["failure_id"])
    rerun = h.db.task(r["rerun_task_id"])
    assert rerun["parent_task_id"] == 411 and "a tool for this now exists: mail-actions" in rerun["prompt"]
    # the rerun fails again for the same missing tool: no second build task for this request
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=?", (rerun["task_id"],))
    r2 = fail(h, rerun["task_id"], error="claude reported an error (error_max_turns) again")
    assert (
        r2["parent_failure_id"] == r["failure_id"]
        and r2["original_task_id"] == 411
        and r2["replan_depth"] == 1
    )
    deliver(
        h, r2["failure_id"], {"decision": "missing_capability", "reason": "x", "spec": MAIL_SPEC}, monkeypatch
    )
    r2 = rec(h, r2["failure_id"])
    assert r2["build_task_id"] is None and r2["status"] == "gave_up"
    assert len(tasks(h, kind="dev")) == 1
    assert "already did not fix it (loop detected)" in out_texts(h)[-1]
    assert f"/failure {r2['failure_id']}" in out_texts(h)[-1]


def test_transient_backoff_2_10_30_with_a_fake_clock_then_cap(h):
    tid = make_task(h)
    err = "API Error: 529 overloaded"
    for attempt in range(3):
        r = fail(h, tid, cause="transient", error=err, subtype="error_during_execution")
        assert r["next_action"] == "retry" and r["status"] == "retrying"
        due = r["next_action_at"]
        mins = RP.BACKOFF_MIN[attempt]
        h.clock.advance(mins * 60 - 1)
        RP.tick(h.service, h.db.clock())
        assert h.db.task(tid)["status"] == "failed"  # not before its time
        h.clock.advance(1)
        assert RP._iso(h.db.clock()) >= due
        RP.tick(h.service, h.db.clock())
        assert h.db.task(tid)["status"] == "queued"  # the same task, back in the queue
        assert rec(h, r["failure_id"])["rerun_task_id"] == tid
        with h.db.tx() as c:
            c.execute("UPDATE task SET status='failed' WHERE task_id=?", (tid,))
    r = fail(h, tid, cause="transient", error=err, subtype="error_during_execution")
    assert r["next_action"] == "tell" and r["status"] == "gave_up" and r["attempt"] == 4
    h.clock.advance(3600)
    RP.tick(h.service, h.db.clock())
    assert h.db.task(tid)["status"] == "failed"
    assert len(tasks(h)) == 1  # never a new task for a transient cause
    lines = out_texts(h)
    assert [x for x in lines if "try again in" in x] and "in 2 min" in lines[0] and "in 10 min" in lines[1]
    assert "in 30 min" in lines[2] and "I stopped trying" in lines[3]


def test_needs_setup_parks_and_the_helper_swap_reruns_once(h):
    helper = h.cfg.home / "libexec" / "harbor-mac"
    helper.parent.mkdir(parents=True, exist_ok=True)
    plist = "<key>CFBundleShortVersionString</key>\n<string>{}</string>"
    helper.write_bytes(b"\0bin\0" + plist.format("1.4.0").encode())
    tid = make_task(h)
    r = fail(
        h,
        tid,
        cause="needs_setup",
        subtype="helper_too_old",
        error="harbor-mac 1.4.0 is too old (helper_too_old): mail junk needs 1.5.0",
    )
    assert r["status"] == "parked" and r["park_condition"] == "helper>=1.5.0" and r["next_action"] == "park"
    assert "This needs one setup step first: swap in the staged harbor-mac helper" in out_texts(h)[-1]
    h.clock.advance(120)
    RP.tick(h.service, h.db.clock())
    assert rec(h, r["failure_id"])["rerun_task_id"] is None
    helper.write_bytes(b"\0bin-new-build\0" + plist.format("1.5.0").encode())  # the morning swap
    RP.tick(h.service, h.db.clock())
    r = rec(h, r["failure_id"])
    assert r["status"] == "rerun" and h.db.task(r["rerun_task_id"])["parent_task_id"] == tid
    RP.tick(h.service, h.db.clock())
    RP.tick(h.service, h.db.clock())
    assert len(tasks(h)) == 2  # the original and exactly one rerun


def test_needs_setup_switch_condition_and_manual_cli(h, monkeypatch, capsys):
    from agent_harbor import cli

    tid = make_task(h)
    r = fail(
        h, tid, cause="needs_setup", subtype="exit_3", error="tcc not_authorized for Calendar", exit_code=3
    )
    assert r["park_condition"] == "manual" and "Tell me when it's done" in out_texts(h)[-1]
    for _ in range(3):
        RP.tick(h.service, h.db.clock())
    assert rec(h, r["failure_id"])["rerun_task_id"] is None  # manual never clears by itself
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    assert cli.main(["failures", "replan", str(tid)]) == 0
    assert "rerun as task" in capsys.readouterr().out
    r = rec(h, r["failure_id"])
    assert h.db.task(r["rerun_task_id"])["parent_task_id"] == tid
    assert cli.main(["failures", "replan", str(tid)]) == 4  # already being handled
    assert cli.main(["failures", "replan", "99999"]) == 6
    # a switch condition clears within a tick of the switch going back on
    tid2 = make_task(h)
    h.switch_file.write_text(json.dumps({"browser": False}))
    r2 = fail(h, tid2, cause="needs_setup", error="browser is switched off")
    assert r2["park_condition"] == "switch:browser"
    RP.tick(h.service, h.db.clock())
    assert rec(h, r2["failure_id"])["rerun_task_id"] is None
    h.switch_file.write_text("{}")
    RP.tick(h.service, h.db.clock())
    assert rec(h, r2["failure_id"])["rerun_task_id"] is not None


# ---- section 18 F2 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        {"name": "mail sender", "does": "send an email reply to a thread", "approval_bound": False},
        {"name": "contact fixer", "does": "update phone numbers", "approval_bound": False},
        {
            "name": "cleaner",
            "does": "delete old newsletters",
            "approval_bound": False,
        },  # 0122: "mail" + delete is mail_delete
        {"name": "rules", "does": "add a rule through harbor-mac", "approval_bound": False},
        {"name": "quiet tool", "does": "does a bland thing", "approval_bound": True},
    ],
)
def test_approval_bound_spec_is_a_dev_task_never_harbor_tools(h, monkeypatch, spec):
    tid = make_task(h)
    r = fail(h, tid)
    deliver(h, r["failure_id"], {"decision": "missing_capability", "reason": "x", "spec": spec}, monkeypatch)
    b = h.db.task(rec(h, r["failure_id"])["build_task_id"])
    assert b["kind"] == "dev" and "harbor-tools" not in b["prompt"]


def test_plain_spec_is_a_personal_harbor_tools_task_and_reruns_when_built(h, monkeypatch):
    tid = make_task(h, prompt="merge these two PDFs from Drive")
    r = fail(h, tid)
    spec = {
        "name": "pdf merger",
        "does": "combine PDF files into one",
        "inputs": "paths",
        "outputs": "a pdf",
        "approval_bound": False,
    }
    deliver(h, r["failure_id"], {"decision": "missing_capability", "reason": "x", "spec": spec}, monkeypatch)
    r = rec(h, r["failure_id"])
    b = h.db.task(r["build_task_id"])
    assert b["kind"] == "chat" and "harbor-tools new pdf-merger" in b["prompt"] and b["parent_task_id"] == tid
    assert "BEGIN UNTRUSTED DATA" in b["prompt"] and r["park_condition"] == f"built:{b['task_id']}"
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='completed' WHERE task_id=?", (b["task_id"],))
    tool = h.tmp / "agent-tools" / "shelly" / "tools" / "pdf-merger"
    tool.mkdir(parents=True)
    RP.tick(h.service, h.db.clock())
    child = h.db.task(rec(h, r["failure_id"])["rerun_task_id"])
    assert child["parent_task_id"] == tid and "a tool for this now exists: pdf-merger" in child["prompt"]


def test_no_daily_caps_under_a_burst_of_20_failures(h, monkeypatch):
    """Task 0143b: no daily diagnosis or build cap (was 12 and 4): 20 different failing requests
    each get their diagnosis and their own tool build."""
    fids = [fail(h, make_task(h, prompt=f"request {i}"))["failure_id"] for i in range(20)]
    rows = [rec(h, f) for f in fids]
    assert all(r["diagnosis_task_id"] is not None for r in rows)
    assert not any("daily limit" in t for t in out_texts(h))
    for i, r in enumerate(rows):
        spec = {"name": f"tool {i}", "does": "read a page", "approval_bound": False}
        deliver(
            h, r["failure_id"], {"decision": "missing_capability", "reason": "x", "spec": spec}, monkeypatch
        )
    builds = [rec(h, r["failure_id"])["build_task_id"] for r in rows]
    assert all(b is not None for b in builds)


def test_the_same_error_three_times_in_a_lineage_stops_as_a_loop(h):
    """Loop detection: the same signature SAME_ERROR_STOP times in one request's lineage."""
    tid = make_task(h)
    r1 = fail(h, tid)
    with h.db.tx() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(run_failure)") if r[1] != "failure_id"]
        for _ in range(RP.SAME_ERROR_STOP - 1):  # earlier attempts of the same request, same error
            c.execute(
                f"INSERT INTO run_failure ({', '.join(cols)}) SELECT {', '.join(cols)} FROM run_failure"
                " WHERE failure_id=?",
                (r1["failure_id"],),
            )
    why = RP.guard(h.db, rec(h, r1["failure_id"]), "rerun", h.db.clock())
    assert why and "loop detected" in why


def test_permission_failure_is_never_retried(h):
    tid = make_task(h)
    r = fail(h, tid, cause="permission", subtype="approval_rejected", error="approval rejected by Owner")
    assert r["next_action"] == "tell" and r["status"] == "gave_up" and r["next_action_at"] is None
    for _ in range(3):
        h.clock.advance(3600)
        RP.tick(h.service, h.db.clock())
    assert len(tasks(h)) == 1 and h.db.task(tid)["status"] == "failed"
    assert "I won't retry it" in out_texts(h)[-1]


def test_same_signature_twice_means_zero_retries_and_one_fix_step(h, monkeypatch):
    tid = make_task(h)
    r1 = fail(h, tid)
    deliver(h, r1["failure_id"], {"decision": "continue", "reason": "progressing"}, monkeypatch)
    r1 = rec(h, r1["failure_id"])
    resume = h.db.task(r1["rerun_task_id"])
    assert r1["next_action"] == "resume" and resume["parent_task_id"] == tid
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=?", (resume["task_id"],))
    n_tasks = len(tasks(h))
    r2 = fail(h, resume["task_id"])  # the same signature as attempt 1
    assert r2["error_signature"] == r1["error_signature"]
    # one fix step: exactly one diagnosis, flagged same_error; nothing rerun or resumed
    assert r2["diagnosis_task_id"] is not None and r2["rerun_task_id"] is None
    assert len(tasks(h)) == n_tasks + 1
    got = deliver(h, r2["failure_id"], {"decision": "continue", "reason": "still going"}, monkeypatch)
    assert "same_error: true" in got["seen"]["prompt"]
    r2 = rec(h, r2["failure_id"])
    assert r2["rerun_task_id"] is None and r2["status"] == "gave_up"
    assert len(tasks(h)) == n_tasks + 1  # zero retries
    h.clock.advance(3600)
    RP.tick(h.service, h.db.clock())
    assert len(tasks(h)) == n_tasks + 1


def test_no_haiku_in_any_lease(h, monkeypatch):
    monkeypatch.setenv("HARBOR_MODEL_REPLAN_DIAGNOSE", "haiku")
    tid = make_task(h)
    r = fail(h, tid)
    got = deliver(h, r["failure_id"], {"decision": "give_up", "reason": "no way"}, monkeypatch)
    assert got["eng"]["model"] == "sonnet" and got["seen"]["model"] == "sonnet"
    # the worker's second layer refuses a Haiku name that reached the lease
    seen = {}

    def session(cfg, system, prompt, schema, model, *rest):
        seen["m"] = model
        return {"decision": "give_up", "reason": "x"}, 0.0

    monkeypatch.setattr(RP, "SESSION", session)
    RP.preview_run(h.cfg, {"model": "claude-haiku-4-5", "data": {"record": {}}, "budget": {"model_ok": True}})
    assert seen["m"] == "sonnet"
    assert all("haiku" not in (u["model"] or "") for u in h.db.query("SELECT model FROM engine_usage"))


def test_kill_switch_off_does_nothing(h):
    h.switch_file.write_text(json.dumps({"replan": False}))
    tid = make_task(h)
    r = fail(h, tid, cause="transient", error="network down")
    assert r["next_action"] is None and r["status"] == "open" and r["diagnosis_task_id"] is None
    RP.tick(h.service, h.db.clock() + timedelta(hours=1))
    assert len(tasks(h)) == 1 and out_texts(h) == []


def test_bad_input_one_ask_card_and_the_rerun_waits_for_his_answer(h, monkeypatch):
    tid = make_task(h, prompt="email Alex about Friday")
    r = fail(h, tid)
    deliver(
        h,
        r["failure_id"],
        {"decision": "bad_input", "reason": "two Alexes", "question": "Which Alex: Alex Kim or Alex Ruiz?"},
        monkeypatch,
    )
    r = rec(h, r["failure_id"])
    child = h.db.task(r["rerun_task_id"])
    assert (
        r["next_action"] == "ask"
        and child["parent_task_id"] == tid
        and child["status"] == "waiting_for_approval"
    )
    asks = h.db.query("SELECT * FROM ask_request WHERE task_id=?", (child["task_id"],))
    assert len(asks) == 1 and asks[0]["question"] == "Which Alex: Alex Kim or Alex Ruiz?"


def test_budget_failure_reruns_on_the_next_local_day(h):
    tid = make_task(h)
    r = fail(h, tid, cause="budget", subtype="error_max_budget_usd", error="max budget reached")
    assert r["status"] == "parked" and r["park_condition"] == "next_day"
    RP.tick(h.service, h.db.clock() + timedelta(minutes=5))
    assert rec(h, r["failure_id"])["rerun_task_id"] is None
    h.clock.advance(86400 + 600)
    RP.tick(h.service, h.db.clock())
    assert h.db.task(rec(h, r["failure_id"])["rerun_task_id"])["parent_task_id"] == tid


def test_bug_opens_an_incident_and_keeps_the_record(h):
    tid = make_task(h)
    r = fail(h, tid, cause="bug", subtype="traceback", error="Traceback (most recent call last): KeyError")
    assert r["status"] == "gave_up" and r["next_action"] == "tell"
    assert h.db.one("SELECT COUNT(*) FROM incident WHERE service='harbor_replan'")[0] == 1


def test_job_failures_and_our_own_steps_start_no_replan(h):
    ev = F.FailureEvent(
        origin="job", person=PERSON, scope=SCOPE, caller="shelly", owner=PERSON, job_id=2, run_id=5
    )
    RP.on_failure(h.db, ev)  # job runs are F3's
    RP.on_failure(h.service, ev)
    assert h.db.query("SELECT * FROM task") == []
    # a re-delivered completion does not act twice
    tid = make_task(h)
    r = fail(h, tid)
    ev2 = F.FailureEvent(
        origin="chat", person=PERSON, scope=SCOPE, caller="shelly", owner=PERSON, task_id=tid
    )
    RP.on_failure(h.service, ev2)
    assert len(tasks(h)) == 2 and rec(h, r["failure_id"])["diagnosis_task_id"] == r["diagnosis_task_id"]


def test_contract_functions_are_scope_bound(h):
    tid = make_task(h)
    fid = record(h, tid)
    assert not RP.rerun(h.service, "someone", "personal:someone", fid).ok
    assert not RP.diagnose(h.service, PERSON, "work", fid).ok
    res = RP.rerun(h.service, PERSON, SCOPE, fid, note="n")
    assert res.ok and h.db.task(res.data["task_id"])["parent_task_id"] == tid


def test_parked_request_is_a_family_action_tracker_item_closed_by_the_rerun(h):
    """0117 I2 fix e: F2 -> S4 with the real tracker (link_source run_failure:<id>)."""
    from agent_harbor import action_tracker as AT

    helper = h.cfg.home / "libexec" / "harbor-mac"
    helper.parent.mkdir(parents=True, exist_ok=True)
    plist = "<key>CFBundleShortVersionString</key>\n<string>{}</string>"
    helper.write_bytes(b"\0bin\0" + plist.format("1.4.0").encode())
    tid = make_task(h)
    r = fail(
        h,
        tid,
        cause="needs_setup",
        subtype="helper_too_old",
        error="harbor-mac 1.4.0 is too old (helper_too_old): mail junk needs 1.5.0",
    )
    item = AT.find_by_source(h.db, r["person"], r["scope"], "run_failure", r["failure_id"])
    assert item and item["origin"] == "failure" and item["status"] == "draft"
    assert item["next_step"].startswith("swap in the staged harbor-mac helper")
    assert item["created_by"] == "replan"
    assert RP.track_parked(h.db, rec(h, r["failure_id"]), "x") == item["item_id"]  # idempotent
    helper.write_bytes(b"\0bin-new-build\0" + plist.format("1.5.0").encode())
    RP.tick(h.service, h.db.clock())
    r = rec(h, r["failure_id"])
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='completed' WHERE task_id=?", (r["rerun_task_id"],))
    RP.tick(h.service, h.db.clock())
    item = AT.find_by_source(h.db, r["person"], r["scope"], "run_failure", r["failure_id"])
    assert rec(h, r["failure_id"])["status"] == "resolved"
    assert item["status"] == "completed" and f"task:{r['rerun_task_id']}" in item["evidence"]
    # a parked request he gives up on (stopped) is cancelled, never shown as done
    tid2 = make_task(h)
    r2 = fail(h, tid2, cause="needs_setup", error="browser is switched off")
    RP.stop(h.service, rec(h, r2["failure_id"]), "dropped")
    item2 = AT.find_by_source(h.db, r2["person"], r2["scope"], "run_failure", r2["failure_id"])
    assert item2["status"] == "cancelled"


# ---- review r1 (0117 fix pass) ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        {"name": "list cleaner", "does": "unsubscribe from newsletters", "approval_bound": False},
        {"name": "lu poster", "does": "POST to the List-Unsubscribe URL", "approval_bound": False},
        {"name": "mac runner", "does": "run osascript snippets", "approval_bound": False},
        {"name": "digest", "does": "emails a weekly digest to the family", "approval_bound": False},
    ],
)
def test_r1_b1_unsubscribe_osascript_and_emailing_are_approval_bound(spec):
    assert RP.approval_bound(spec)


def test_r1_b1_unsubscribe_finds_the_mail_unsubscribe_op(h, monkeypatch):
    monkeypatch.setattr(mail_actions, "AVAILABLE_OPS", frozenset({"mail_junk", "mail_unsubscribe"}))
    assert "mail_unsubscribe" in (RP.present_tool(h.db, "shelly", {"name": "unsubscribe"}) or "")
    assert "unsubscrib" in RP.SYSTEM.split("approval_bound (true if", 1)[1].split("\n", 1)[0]


def test_r1_b2_existing_tool_and_the_same_signature_means_no_second_rerun(h, monkeypatch):
    install_helper(h)  # task 0122: helper ops are ready only with harbor-mac 1.5+
    monkeypatch.setattr(mail_actions, "AVAILABLE_OPS", frozenset({"mail_junk", "mail_unsubscribe"}))
    tid = make_task(h, task_id=411)
    r1 = fail(h, tid)
    ans = {"decision": "missing_capability", "reason": "x", "spec": MAIL_SPEC}
    deliver(h, r1["failure_id"], ans, monkeypatch)
    child = h.db.task(rec(h, r1["failure_id"])["rerun_task_id"])
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=?", (child["task_id"],))
    r2 = fail(h, child["task_id"])  # the same signature as attempt 1
    assert r2["error_signature"] == r1["error_signature"] and r2["diagnosis_task_id"] is not None
    n = len(tasks(h))
    deliver(h, r2["failure_id"], ans, monkeypatch)
    r2 = rec(h, r2["failure_id"])
    assert r2["rerun_task_id"] is None and r2["build_task_id"] is None and r2["status"] == "gave_up"
    assert len(tasks(h)) == n  # zero further retries; the diagnosis was the one fix step


def test_r1_b2_bad_input_after_an_answer_with_the_same_signature_stops(h, monkeypatch):
    tid = make_task(h)
    r1 = fail(h, tid)
    deliver(h, r1["failure_id"], {"decision": "bad_input", "reason": "x", "question": "Which?"}, monkeypatch)
    r1 = rec(h, r1["failure_id"])
    assert r1["next_action"] == "ask"
    child = r1["rerun_task_id"]
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=?", (child,))
    r2 = fail(h, child)
    n = len(tasks(h))
    deliver(h, r2["failure_id"], {"decision": "bad_input", "reason": "x", "question": "Which?"}, monkeypatch)
    r2 = rec(h, r2["failure_id"])
    assert r2["status"] == "gave_up" and r2["rerun_task_id"] is None and len(tasks(h)) == n


@pytest.mark.parametrize("origin", ["engine", "preview", "local", "other"])
def test_r1_sf1_engine_and_awareness_steps_are_not_replanned(h, origin):
    tid = make_task(h)
    r = fail(h, tid, origin=origin)
    assert r["next_action"] == "none" and r["diagnosis_task_id"] is None and r["rerun_task_id"] is None
    assert len(tasks(h)) == 1


# ---- task 0122: existing ops first, never build what exists; the spam rule on reruns ----------------
# Task 0122 item 2: replan tried to build a tool that already exists.
#
# A request to unsubscribe from a sender hit its turn limit; the diagnosis
# said missing_capability "Junk and unsubscribe", and replan opened a dev task to build it. The X1
# mail ops (mail_junk, mail_block, mail_unsubscribe, mail_auth) already cover that. Now: existing
# ops are checked first (aliases included); if they need setup (helper too old, switch off) the
# request is parked on that condition and rerun after it clears, never built. Every rerun of a mail
# spam/junk/unsubscribe request carries the handoff section 5 item 2 rule.

SPEC_647 = {  # the shape of the r2 diagnosis that opened dev task 647
    "name": "Junk and unsubscribe",
    "does": "Move a message to Junk, block the sender and unsubscribe from its list",
    "inputs": "account, message id",
    "outputs": "what was done",
    "approval_bound": True,
}
ANS = {"decision": "missing_capability", "reason": "no tool to junk or unsubscribe", "spec": SPEC_647}


def test_aliases_find_the_mail_ops_for_a_differently_named_spec():
    ops = RP.existing_ops(SPEC_647)
    assert {"mail_junk", "mail_block", "mail_unsubscribe"} <= set(ops)
    assert RP.existing_ops({"name": "spam sender check", "does": "SPF DKIM DMARC verdict"})
    assert RP.existing_ops({"name": "pdf merger", "does": "merge two PDF files"}) == []


def test_existing_needs_setup_tool_is_parked_not_built(h, monkeypatch):
    install_helper(h, "1.4.0")  # installed helper older than 1.5; 1.6 staged
    tid = make_task(h, task_id=411)
    r = fail(h, tid)
    deliver(h, r["failure_id"], ANS, monkeypatch)
    r = rec(h, r["failure_id"])
    assert r["build_task_id"] is None and tasks(h, kind="dev") == []
    assert r["status"] == "parked" and r["next_action"] == "park" and r["park_condition"] == "helper>=1.5.0"
    line = out_texts(h)[-1]
    assert "waiting for the helper 1.6.1 swap" in line and "installed: 1.4" in line
    # nothing runs before the swap
    RP.tick(h.service, h.db.clock())
    assert rec(h, r["failure_id"])["rerun_task_id"] is None
    # the swap -> one rerun of 411, carrying the spam rule
    install_helper(h, "1.6.0")
    RP.tick(h.service, h.db.clock())
    r = rec(h, r["failure_id"])
    child = h.db.task(r["rerun_task_id"])
    assert r["status"] == "rerun" and child["parent_task_id"] == 411
    assert child["prompt"].startswith(MAIL_411) and RP.MAIL_RULE_NOTE in child["prompt"]
    RP.tick(h.service, h.db.clock())
    assert len(tasks(h, kind="dev")) == 0 and len([t for t in tasks(h) if t["parent_task_id"] == 411]) == 1


def test_mail_switch_off_parks_on_the_switch(h, monkeypatch):
    install_helper(h, "1.6.0")
    h.switch_file.write_text(json.dumps({"mail_actions": False}))
    SW.set_path(h.switch_file)
    tid = make_task(h, task_id=411)
    r = fail(h, tid)
    deliver(h, r["failure_id"], ANS, monkeypatch)
    r = rec(h, r["failure_id"])
    assert r["status"] == "parked" and r["park_condition"] == "switch:mail_actions"
    assert r["build_task_id"] is None and tasks(h, kind="dev") == []


def test_ready_tool_reruns_with_the_spam_rule_never_unsubscribe(h, monkeypatch):
    install_helper(h, "1.6.0")
    tid = make_task(h, task_id=411)
    r = fail(h, tid)
    deliver(h, r["failure_id"], ANS, monkeypatch)
    r = rec(h, r["failure_id"])
    assert r["build_task_id"] is None and r["status"] == "rerun"
    p = h.db.task(r["rerun_task_id"])["prompt"]
    note = RP.MAIL_RULE_NOTE
    assert note in p and p.count(note) == 1
    # the rule itself: spam is junk + block only, never unsubscribe; unsubscribe only legitimate, carded
    assert "spam verdict means junk and block only" in note and "never unsubscribe" in note
    assert "only for legitimate bulk mail" in note
    # review r3 minor 5: only the mailto form gets a card; one-click is a POST without one
    assert "one-click POST runs without a card" in note and "mailto unsubscribe always goes through" in note


def test_a_non_mail_rerun_gets_no_mail_rule(h, monkeypatch):
    tid = make_task(h, prompt="summarize the PTA minutes in my Drive", task_id=500)
    r = fail(h, tid)
    deliver(h, r["failure_id"], {"decision": "continue", "reason": "progressing"}, monkeypatch)
    child = h.db.task(rec(h, r["failure_id"])["rerun_task_id"])
    assert RP.MAIL_RULE_NOTE not in child["prompt"]


@pytest.mark.parametrize(
    "spec",
    [
        {"name": "invoice check", "does": "check whether a vendor invoice PDF is legitimate"},
        {"name": "grocery reorder", "does": "one-click reorder of groceries"},
        {"name": "junk list", "does": "list junk to throw away"},
        {"name": "text filter", "does": "filter spam iMessages"},
        {"name": "privacy opt out", "does": "opt out of data broker sites"},
    ],
)
def test_r3_aliases_need_a_mail_word_nearby(spec):
    assert RP.existing_ops(spec) == []


def test_r3_park_refused_by_the_loop_guard_stops_without_promising_a_rerun(h, monkeypatch):
    install_helper(h, "1.4.0")
    tid = make_task(h, task_id=411)
    r = fail(h, tid)
    monkeypatch.setattr(
        RP, "guard", lambda db, rec, what, now: "the rerun limit is used up" if what == "rerun" else None
    )
    deliver(h, r["failure_id"], ANS, monkeypatch)
    r = rec(h, r["failure_id"])
    assert r["status"] == "gave_up" and r["park_condition"] is None and r["build_task_id"] is None
    assert not any("I'll run your request again" in t for t in out_texts(h))
    assert "the rerun limit is used up" in out_texts(h)[-1]
