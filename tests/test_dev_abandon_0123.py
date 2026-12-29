"""Task 0123: close a stuck change track; a review that fails on its machine does not sit in
`reviewing`; incidents CLI; the MacBook worker plist keeps the Claude Code pin.

Shape: change track 1 (task 647) in `reviewing`, its review task failed in 3 s on
Inky ("claude --version reports 2.1.314; pinned 2.1.311"), failure record 1 (task 411) parked on
`merged:647`. Offline, with the phase 3 world (real harbor-merge, two fake workers)."""

from __future__ import annotations

import json
import plistlib
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness
from test_phase3_review_merge import World, run_to_review
from test_replan_f2 import make_task, record

from agent_harbor import cli, dev_admin, incidents
from agent_harbor import replan as RP
from agent_harbor.awareness import switches as SW
from agent_harbor.config import PINNED_CLAUDE_VERSION
from agent_harbor.worker import plist_template

PIN_ERROR = "claude --version reports 2.1.314; pinned 2.1.311. Refusing to run."


@pytest.fixture
def world(tmp_path, monkeypatch):
    sw = tmp_path / "awareness.json"
    sw.write_text(json.dumps({"replan": True}))
    SW.set_path(sw)
    monkeypatch.delenv("HARBOR_TOOLS_AGENT", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    w = World(tmp_path, monkeypatch)
    with w.h.db.tx() as c:
        c.execute("INSERT INTO profile_person (person, created_at) VALUES ('owner', ?)", (w.h.db.now(),))
    w.h.conv = int(w.conv["conversation_id"])
    yield w
    SW.set_path(None)


def fail_review_on_pin(world, monkeypatch, reviewer):
    """The reviewer's claude reports another version: the review task fails before any model run."""
    monkeypatch.setenv("FAKE_CLAUDE_VERSION", "2.1.314")
    res = reviewer.run_once()
    monkeypatch.delenv("FAKE_CLAUDE_VERSION")
    assert res["status"] == "failed"
    return res


def parked_on(world, dev_task: int) -> int:
    """Failure record 1's shape: a request parked until the dev change that builds its tool merges."""
    tid = make_task(world.h)
    return record(
        world.h,
        tid,
        cause="missing_capability",
        status="parked",
        next_action="build_tool",
        park_condition=f"merged:{dev_task}",
        build_task_id=dev_task,
    ), tid


# ---- 1. abandon -------------------------------------------------------------------------------------


def test_abandon_a_track_stuck_in_reviewing_keeps_branch_and_rows_and_releases_the_parked_replan(
    world, monkeypatch, capsys
):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    assert tr["state"] == "reviewing"
    fid, req_task = parked_on(world, tr["origin_task_id"])
    review_tid = tr["review_task_id"]
    before = world.h.db.one("SELECT COUNT(*) AS n FROM task")["n"]

    # owner only: refused inside an agent session (guardrail)
    monkeypatch.setenv("HARBOR_TOOLS_AGENT", "shelly")
    monkeypatch.setenv("HARBOR_HOME", str(world.h.cfg.home))
    assert cli.main(["dev", "abandon", str(tr["track_id"]), "--reason", "x"]) == 3
    monkeypatch.delenv("HARBOR_TOOLS_AGENT")
    assert world.h.db.track(tr["track_id"])["state"] == "reviewing"

    assert cli.main(["dev", "abandon", str(tr["track_id"]), "--reason", "review machine broken"]) == 0
    out = capsys.readouterr().out
    assert "reviewing -> rejected" in out and f"released failure records: {fid}" in out
    t = world.h.db.track(tr["track_id"])
    assert t["state"] == "rejected" and t["last_error"] == "abandoned by the owner: review machine broken"
    assert t["head_sha"] == sha and t["branch"] == tr["branch"]
    # the queued review is cancelled; no row deleted; the branch is still on the bare repo
    assert world.h.db.task(review_tid)["status"] == "cancelled"
    assert world.h.db.one("SELECT COUNT(*) AS n FROM task")["n"] == before
    assert world.tip(f"refs/heads/{tr['branch']}") == sha
    assert world.main() == world.main0
    # the reviewer finds nothing to do afterwards
    assert reviewer.run_once() is None
    world.h.service.advance_pipeline()
    assert world.h.db.track(tr["track_id"])["state"] == "rejected"
    # the topic is told; audit kept
    assert any("You dropped the change “" in x and "review machine broken" in x for x in world.topic_texts())
    ev = world.h.db.one("SELECT * FROM audit_event WHERE operation='change.abandoned'")
    assert ev["actor"] == "cli:owner" and json.loads(ev["metadata"])["released_failures"] == [fid]
    # the parked request: open again, told once, and `failures replan` decides it again
    r = world.h.db.one("SELECT * FROM run_failure WHERE failure_id=?", (fid,))
    assert r["status"] == "open" and r["park_condition"] is None and r["next_action"] is None
    assert r["build_task_id"] == tr["origin_task_id"]  # history kept (the loop guard counts it)
    told = [x["text"] for x in world.h.db.outbound() if "was dropped" in x["text"]]
    assert len(told) == 1 and f"/failure {fid}" in told[0]
    assert "I stopped this request" in told[0] and f"failures replan {req_task}" in told[0]
    assert "will not run by itself" in told[0]
    seen = []
    monkeypatch.setattr(RP, "decide", lambda co, rec: seen.append(rec["failure_id"]) or "diagnose")
    code, text = RP.replan_task(RP._Shim(world.h.db, world.h.cfg), req_task)
    assert code == 0 and seen == [fid] and "diagnose" in text
    # again: already rejected -> resumable, nothing left to do, exit 0, no second topic line
    assert cli.main(["dev", "abandon", str(tr["track_id"]), "--reason", "again"]) == 0
    assert "already rejected" in capsys.readouterr().out
    assert len([x for x in world.topic_texts() if "You dropped the change" in x]) == 1
    assert cli.main(["dev", "abandon", "999", "--reason", "x"]) == 6
    capsys.readouterr()
    assert cli.main(["dev", "list"]) == 0
    assert "no change tracks open" in capsys.readouterr().out


def test_abandon_needs_a_reason_and_leaves_merged_tracks_alone(world):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    assert dev_admin.abandon(world.h.db, tr["track_id"], "   ")[0] == 2
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert world.track()["state"] == "merged"
    code, text = dev_admin.abandon(world.h.db, tr["track_id"], "late")
    assert code == 4 and "already merged" in text


def test_a_parked_replan_rerun_is_released_by_the_tick_rule_too(world):
    """Without the CLI, the replan tick already reads a rejected track as `failed` for merged:<n>."""
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    dev_admin.abandon(world.h.db, tr["track_id"], "no")
    assert RP._build_state(world.h.db, f"merged:{tr['origin_task_id']}") == "failed"


# ---- 2. a review that fails on its machine ------------------------------------------------------------


def test_review_failing_on_the_version_pin_blocks_the_track_tells_once_and_retry_rereviews(
    world, monkeypatch
):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    rt = tr["review_task_id"]
    fail_review_on_pin(world, monkeypatch, reviewer)
    t = world.h.db.track(tr["track_id"])
    assert t["state"] == "blocked" and t["last_error"].startswith(
        f"review_env: task {rt}: claude --version reports"
    )
    notices = [x for x in world.topic_texts() if "could not run" in x]
    assert len(notices) == 1
    # task 0143: no task number in the text; [Run again] / [Details] act on the review task
    assert f"/retry {rt}" not in notices[0] and "dev abandon" not in notices[0]  # 0143e: behind Details
    assert "Details shows how to drop" in notices[0]
    full = world.h.service.task_text(f"{rt} full")
    assert f"agent-harbor dev abandon {tr['track_id']}" in full
    (row,) = [r for r in world.h.db.outbound() if "could not run" in r["text"] and r["reply_markup"]]
    assert f"tc:r:{rt}" in row["reply_markup"] and f"tc:d:{rt}" in row["reply_markup"]
    assert "nothing was merged" in notices[0]
    world.h.service.advance_pipeline()
    assert len([x for x in world.topic_texts() if "could not run" in x]) == 1
    # /retry before the machine is fixed: back in review, fails again, NOT announced again
    text = world.h.service.retry_text(str(rt), f"telegram:{AUTH}")
    assert "back in review" in text and world.h.db.track(tr["track_id"])["state"] == "reviewing"
    fail_review_on_pin(world, monkeypatch, reviewer)
    assert world.h.db.track(tr["track_id"])["state"] == "blocked"
    assert len([x for x in world.topic_texts() if "could not run" in x]) == 1
    # the machine is fixed: /retry reviews it and it merges through the normal gate
    world.h.service.retry_text(str(rt), f"telegram:{AUTH}")
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert world.track()["state"] == "merged" and world.main() == sha


def test_a_track_already_stuck_with_a_failed_review_is_blocked_on_the_next_round(world, monkeypatch):
    """Track 1 today: the review failed before this code; the next pipeline round fixes the state."""
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    with world.h.db.tx() as c:  # what the old code left: reviewing + a failed review task
        c.execute(
            "UPDATE task SET status='failed', error=? WHERE task_id=?", (PIN_ERROR, tr["review_task_id"])
        )
    world.h.service.advance_pipeline()
    t = world.h.db.track(tr["track_id"])
    assert t["state"] == "blocked" and "pinned 2.1.311" in t["last_error"]
    assert len([x for x in world.topic_texts() if "could not run" in x]) == 1
    assert dev_admin.abandon(world.h.db, tr["track_id"], "drop it")[0] == 0
    assert world.h.db.track(tr["track_id"])["state"] == "rejected"


def test_a_review_failing_for_another_reason_stays_in_review():
    assert dev_admin.review_env_failure(PIN_ERROR).startswith("claude --version reports 2.1.314")
    assert dev_admin.review_env_failure("cannot run /x/claude --version: [Errno 2]")
    assert dev_admin.review_env_failure("claude reported an error (error_max_turns)") is None
    assert dev_admin.review_env_failure(None) is None


# ---- 3. incidents CLI ---------------------------------------------------------------------------------


def _incident(h, title: str, service: str) -> int:
    """An incident as the coordinator records one (the same writer selfheal events go through)."""
    iid = incidents.record_event(
        h.db, incidents.harbor_event(service, "alert", "warning", title, "m", f"k-{title}")
    )
    assert iid is not None
    return iid


def test_incidents_cli_lists_and_resolves_like_the_button(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HARBOR_TOOLS_AGENT", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    h = Harness(tmp_path)
    a = _incident(h, "reminders not_authorized", "harbor_mac")
    b = _incident(h, "tcc prompt", "harbor_tcc_watch")
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    assert cli.main(["incidents", "list"]) == 0
    out = capsys.readouterr().out
    assert f"{a}  open" in out and "tcc prompt" in out
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli.main(["incidents", "resolve", str(a), "--reason", "connector reset"]) == 3
    monkeypatch.delenv("CLAUDECODE")
    assert cli.main(["incidents", "resolve", str(a), "--reason", " "]) == 2
    assert cli.main(["incidents", "resolve", str(a), "--reason", "connector reset 10-28"]) == 0
    row = incidents.incident(h.db, a)
    assert row["status"] == "resolved" and row["resolved_by"] == "cli:owner"
    assert row["notify_state"] in ("post", "edit")  # the coordinator posts/edits the Selfheal message
    assert "by Owner" in incidents.status_line(row)
    ev = h.db.one("SELECT * FROM audit_event WHERE operation='incident.resolve'")
    assert json.loads(ev["metadata"])["reason"] == "connector reset 10-28"
    assert cli.main(["incidents", "resolve", str(a), "--reason", "again"]) == 4
    assert cli.main(["incidents", "resolve", "999", "--reason", "x"]) == 6
    assert h.db.one("SELECT COUNT(*) AS n FROM incident")["n"] == 2  # never deleted
    capsys.readouterr()
    assert cli.main(["incidents", "list"]) == 0
    out = capsys.readouterr().out
    assert "tcc prompt" in out and "reminders" not in out
    assert cli.main(["incidents", "list", "--all"]) == 0
    assert "reminders" in capsys.readouterr().out
    # the button path is the same function (no reason)
    assert incidents.resolve(h.db, b, f"telegram:{AUTH}")
    assert incidents.incident(h.db, b)["status"] == "resolved"


# ---- 4. the MacBook worker plist keeps the pin --------------------------------------------------------


def test_worker_plist_renders_the_pinned_versions_path(capsys):
    text = plist_template.render("/Users/laptopowner", "http://100.64.0.10:8740", "inky")
    env = plistlib.loads(text.encode())["EnvironmentVariables"]
    assert env["HARBOR_CLAUDE_BIN"] == f"/Users/laptopowner/.local/share/claude/versions/{PINNED_CLAUDE_VERSION}"
    assert env["HARBOR_CLAUDE_BIN"] == "/Users/laptopowner/.local/share/claude/versions/2.1.311"
    assert env["HARBOR_AGENT_NAME"] == "inky" and env["DISABLE_AUTOUPDATER"] == "1"
    assert "__" not in text.split("-->", 1)[1]
    assert ".local/bin/claude<" not in text
    other = plist_template.render("/Users/x", "http://127.0.0.1:8740", "shelly", pinned="2.1.320")
    assert "versions/2.1.320<" in other
    with pytest.raises(ValueError):
        plist_template.render("/Users/x", "http://127.0.0.1:8740", "inky", pinned="latest")
    assert (
        cli.main(
            [
                "worker-plist",
                "--home",
                "/Users/laptopowner",
                "--coordinator-url",
                "http://100.64.0.10:8740",
                "--agent-name",
                "inky",
            ]
        )
        == 0
    )
    assert f"versions/{PINNED_CLAUDE_VERSION}</string>" in capsys.readouterr().out
    assert Path(plist_template.TEMPLATE).is_file()
    _ = MINI_TOKEN  # the mini plist (launchd/mini/) is a fixed file and not part of this render


# ---- review fixes on c425a31 ------------------------------------------------------------------------


def test_abandon_refuses_tracks_a_step_may_be_merging(world):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    for state in ("opening", "evaluating", "approved"):
        with world.h.db.tx() as c:
            c.execute("UPDATE change_track SET state=? WHERE track_id=?", (state, tr["track_id"]))
        code, text = dev_admin.abandon(world.h.db, tr["track_id"], "no")
        assert code == 5 and state in text and "run this again" in text
        assert world.h.db.track(tr["track_id"])["state"] == state


def test_a_block_or_merge_from_a_stale_snapshot_never_overwrites_rejected(world):
    author, reviewer, sha = run_to_review(world)
    snap = world.track()
    dev_admin.abandon(world.h.db, snap["track_id"], "drop")
    pipe = world.h.service.review
    pipe._block(snap, "late block")
    assert world.h.db.track(snap["track_id"])["state"] == "rejected"
    pipe._merge(snap, sha, "low", "mini-worker")
    assert world.h.db.track(snap["track_id"])["state"] == "rejected" and world.main() == world.main0


def test_abandon_resumes_leftovers_on_a_rejected_track(world):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    fid, _ = parked_on(world, tr["origin_task_id"])
    # a crash after the state change: the track is rejected, its review still queued, record parked
    with world.h.db.tx() as c:
        c.execute(
            "UPDATE change_track SET state='rejected', last_error='abandoned by the owner: x'"
            " WHERE track_id=?",
            (tr["track_id"],),
        )
    code, text = dev_admin.abandon(world.h.db, tr["track_id"], "finish")
    assert code == 0 and "leftovers done" in text
    assert world.h.db.task(tr["review_task_id"])["status"] == "cancelled"
    assert world.h.db.one("SELECT status FROM run_failure WHERE failure_id=?", (fid,))["status"] == "open"


def test_a_stale_tick_stop_never_overwrites_a_released_record(world):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    fid, _ = parked_on(world, tr["origin_task_id"])
    snap = world.h.db.one("SELECT * FROM run_failure WHERE failure_id=?", (fid,))
    dev_admin.abandon(world.h.db, tr["track_id"], "drop")
    RP.stop(world.h.service, snap, "building the tool did not work out", expect_status="parked")
    assert world.h.db.one("SELECT status FROM run_failure WHERE failure_id=?", (fid,))["status"] == "open"


def test_retry_moves_the_track_back_before_queueing_and_undoes_on_refusal(world, monkeypatch):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    rt = tr["review_task_id"]
    fail_review_on_pin(world, monkeypatch, reviewer)
    seen = {}
    orig = world.h.db.retry_task

    def spy(tid, actor):
        seen["state"] = world.h.db.track(tr["track_id"])["state"]
        return orig(tid, actor=actor)

    monkeypatch.setattr(world.h.db, "retry_task", spy)
    world.h.service.retry_text(str(rt), f"telegram:{AUTH}")
    assert seen["state"] == "reviewing"
    # a refused retry puts it back to blocked
    monkeypatch.setattr(world.h.db, "retry_task", lambda tid, actor: (False, "no"))
    with world.h.db.tx() as c:
        c.execute("UPDATE change_track SET state='blocked' WHERE track_id=?", (tr["track_id"],))
    assert "Not retried" in world.h.service.retry_text(str(rt), f"telegram:{AUTH}")
    assert world.h.db.track(tr["track_id"])["state"] == "blocked"


def test_check_config_warns_when_the_pinned_binary_is_missing(tmp_path):
    lib = tmp_path / "Library" / "LaunchAgents"
    lib.mkdir(parents=True)
    plist = plist_template.installed_plist(tmp_path / "agent-harbor")
    assert plist == lib / "com.agentharbor.worker.plist"
    assert plist_template.pin_warnings(plist) == []  # no worker plist on this machine: nothing
    text = plist_template.render(str(tmp_path), "http://127.0.0.1:8740", "shelly")
    plist.write_text(text)
    w = plist_template.pin_warnings(plist)
    assert len(w) == 1 and "does not exist" in w[0] and PINNED_CLAUDE_VERSION in w[0]
    binp = tmp_path / ".local/share/claude/versions" / PINNED_CLAUDE_VERSION
    binp.parent.mkdir(parents=True)
    binp.write_text("x")
    assert plist_template.pin_warnings(plist) == []
    plist.write_text(text.replace(f"versions/{PINNED_CLAUDE_VERSION}<", "versions/2.1.314<"))
    (binp.parent / "2.1.314").write_text("x")
    assert any("the pin is" in x for x in plist_template.pin_warnings(plist))
