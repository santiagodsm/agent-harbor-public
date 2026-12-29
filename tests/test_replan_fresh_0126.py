"""Task 0126: one owner-granted fresh diagnosis per failure record.

Shape: failure record 1 (task 411) was diagnosed once, parked on a dev change, then
released by `dev abandon`. `failures replan 411` answered "failure 1: tell" and the record ended
`gave_up`: the loop guard's "already diagnosed once". Now the release (or `--fresh`) allows exactly
one more diagnosis; every other cap still holds. Offline, with the F2 harness."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import test_replan_f2 as F2
from test_replan_f2 import deliver, fail, make_task, out_texts, rec, record, tasks

from agent_harbor import cli, dev_admin
from agent_harbor import replan as RP


@pytest.fixture
def h(tmp_path, monkeypatch):
    """The F2 harness (test_replan_f2.h), reused without importing the fixture name."""
    yield from F2.h.__wrapped__(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _owner_shell(monkeypatch):
    # the suite itself may run inside Claude Code: the owner guard would refuse --fresh
    monkeypatch.delenv("HARBOR_TOOLS_AGENT", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)


def shim(h):
    return RP._Shim(h.db, h.cfg)


def diagnosed(h, **cols) -> tuple[int, int]:
    """A turn_limit record whose one diagnosis already ran (record 1's history)."""
    tid = make_task(h)
    old = make_task(h, prompt="old diagnosis step", status="completed")
    fid = record(h, tid, diagnosis_task_id=old, **cols)
    return fid, tid


def give_up(h, fid, monkeypatch):
    deliver(h, fid, {"decision": "give_up", "reason": "nothing more to try"}, monkeypatch)
    assert rec(h, fid)["status"] == "gave_up"


def test_released_record_diagnoses_once_then_a_second_replan_is_refused(h, monkeypatch):
    dev_task = make_task(h, prompt="build mail actions", status="running")
    fid, tid = diagnosed(
        h,
        status="parked",
        next_action="build_tool",
        park_condition=f"merged:{dev_task}",
        build_task_id=dev_task,
    )
    assert dev_admin.release_parked(h.db, [dev_task], "change 1 was abandoned") == [fid]
    r = rec(h, fid)
    assert r["status"] == "open" and r["fresh_look"] == "granted"
    told = [t for t in out_texts(h) if "was dropped" in t]
    assert len(told) == 1 and f"failures replan {tid}` takes one fresh look" in told[0]

    code, text = RP.replan_task(shim(h), tid)
    r = rec(h, fid)
    assert (code, text) == (0, f"failure {fid}: diagnose")
    assert r["status"] == "diagnosing" and r["fresh_look"] == "used"
    give_up(h, fid, monkeypatch)

    n = len(tasks(h))
    code, text = RP.replan_task(shim(h), tid)
    assert text == f"failure {fid}: tell" and rec(h, fid)["status"] == "gave_up"
    assert "already diagnosed once" in out_texts(h)[-1]
    assert len(tasks(h)) == n  # no third diagnosis
    # a second release cannot grant again (compare-and-set from NULL)
    assert RP.grant_fresh(h.db, fid, "again") is False and rec(h, fid)["fresh_look"] == "used"


def test_fresh_on_a_never_released_record_gives_one_extra_look_then_refuses(h, monkeypatch):
    fid, tid = diagnosed(h, status="gave_up", next_action="tell")
    # without --fresh: the guard refuses (the 10-30 behaviour); replan never grants by itself
    assert RP.replan_task(shim(h), tid)[1] == f"failure {fid}: tell"
    assert rec(h, fid)["fresh_look"] is None

    assert RP.replan_task(shim(h), tid, fresh=True) == (0, f"failure {fid}: diagnose")
    assert rec(h, fid)["fresh_look"] == "used"
    give_up(h, fid, monkeypatch)

    n = len(tasks(h))
    code, text = RP.replan_task(shim(h), tid, fresh=True)
    assert code == 4 and "fresh look was already given" in text
    assert RP.replan_task(shim(h), tid)[1] == f"failure {fid}: tell"
    assert len(tasks(h)) == n


def test_fresh_is_owner_only(h, monkeypatch):
    fid, tid = diagnosed(h, status="gave_up", next_action="tell")
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    for var, val in (("HARBOR_TOOLS_AGENT", "shelly"), ("CLAUDECODE", "1")):
        monkeypatch.setenv(var, val)
        assert cli.main(["failures", "replan", str(tid), "--fresh"]) == 3
        monkeypatch.delenv(var)
    assert rec(h, fid)["fresh_look"] is None and rec(h, fid)["status"] == "gave_up"


def test_same_error_rule_still_holds_after_the_fresh_look(h, monkeypatch):
    tid = make_task(h)
    r1 = fail(h, tid)
    deliver(h, r1["failure_id"], {"decision": "continue", "reason": "progressing"}, monkeypatch)
    resume = rec(h, r1["failure_id"])["rerun_task_id"]
    with h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=?", (resume,))
    r2 = fail(h, resume)  # the same signature
    deliver(h, r2["failure_id"], {"decision": "continue", "reason": "still going"}, monkeypatch)
    assert rec(h, r2["failure_id"])["status"] == "gave_up"

    assert RP.replan_task(shim(h), resume, fresh=True)[1] == f"failure {r2['failure_id']}: diagnose"
    n = len(tasks(h))
    got = deliver(h, r2["failure_id"], {"decision": "continue", "reason": "still going"}, monkeypatch)
    assert "same_error: true" in got["seen"]["prompt"]
    r2 = rec(h, r2["failure_id"])
    assert r2["status"] == "gave_up" and r2["rerun_task_id"] is None and r2["fresh_look"] == "used"
    assert len(tasks(h)) == n  # zero retries


def test_permission_failure_is_still_never_retried_with_fresh(h):
    tid = make_task(h)
    r = fail(h, tid, cause="permission", subtype="approval_rejected", error="approval rejected by Owner")
    assert r["status"] == "gave_up"
    assert RP.replan_task(shim(h), tid, fresh=True)[1] == f"failure {r['failure_id']}: tell"
    r = rec(h, r["failure_id"])
    assert r["diagnosis_task_id"] is None and r["rerun_task_id"] is None and r["status"] == "gave_up"
    assert len(tasks(h)) == 1 and "I won't retry it" in out_texts(h)[-1]


def _local(h, hour: int):
    from agent_harbor.engine import budget as B

    day = h.clock.t.astimezone(ZoneInfo(B.caps().zone()))
    return datetime(day.year, day.month, day.day, hour, tzinfo=day.tzinfo)


def test_0126b_a_fresh_look_does_not_drop_the_earlier_diagnosis_from_the_daily_count(h, monkeypatch):
    h.clock.t = _local(h, 9)
    tid = make_task(h)
    fid = fail(h, tid)["failure_id"]
    first = rec(h, fid)["diagnosis_task_id"]
    assert first is not None
    deliver(h, fid, {"decision": "missing_capability", "reason": "x", "spec": F2.MAIL_SPEC}, monkeypatch)
    dev_task = make_task(h, prompt="build mail actions", status="running")
    with h.db.tx() as c:  # parked on the change that builds the tool, then the owner drops it
        c.execute(
            "UPDATE run_failure SET status='parked', park_condition=? WHERE failure_id=?",
            (f"merged:{dev_task}", fid),
        )
    assert dev_admin.release_parked(h.db, [dev_task], "abandoned") == [fid]
    h.clock.t = _local(h, 15)
    assert RP.replan_task(shim(h), tid) == (0, f"failure {fid}: diagnose")
    assert rec(h, fid)["diagnosis_task_id"] != first
    # task 0143b: no daily diagnosis cap; another request is diagnosed too
    assert fail(h, make_task(h, prompt="another"))["diagnosis_task_id"] is not None


@pytest.mark.parametrize("cond", ["next_day", "manual"])
def test_0126b_fresh_on_a_setup_or_next_day_park_reruns_without_spending_the_grant(h, cond):
    fid, tid = diagnosed(h, cause="needs_setup", status="parked", next_action="rerun", park_condition=cond)
    code, text = RP.replan_task(shim(h), tid, fresh=True)
    assert code == 0 and "rerun as task" in text
    assert rec(h, fid)["fresh_look"] is None  # still available for a later diagnosis
