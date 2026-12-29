"""2026-10-27 task 0024: coding from Telegram with cross-review between Shelly and Inky.

Offline, on the Phase 3 world (two workers with their own gateway keys, the real harbor-shell,
hooks and harbor-merge, one agent.sqlite, fake Telegram): the reviewer must be the OTHER gateway
identity; when it is offline the change waits with a notice; the owner's "Approve without review"
is a two-step owner override recorded by harbor-merge apart from agent reviews; the merge door's
exact-flag allowlist covers the new subcommand and flag.
"""

from __future__ import annotations

import json
import plistlib
import sqlite3
import subprocess
from pathlib import Path

import pytest
import test_phase3_review_merge as p3
from conftest import GATEWAY, PY, git
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, STRANGER
from test_merge_path import run_door, ssh_world  # noqa: F401  (fixture)

from agent_harbor.coordinator.review import callback_data, override_data
from agent_harbor.merge_gate import MergeDenied

ROOT = Path(__file__).resolve().parents[1]
REPO, world = p3.REPO, p3.world  # noqa: F811  (fixture re-export)


def to_waiting(w, objective="please edit docs/notes.md"):
    """Inky authors and pushes; Shelly (the reviewer) is not online: the change waits."""
    author = w.worker(MACBOOK_TOKEN)
    w.dev(objective)
    assert author.run_once()["status"] == "completed", w.h.db.task(1)["error"]
    w.h.service.advance_pipeline()
    tr = w.track()
    assert tr["state"] == "reviewing" and tr["waiting_notice_sha"] == tr["head_sha"]
    return author, tr


def waiting_notice(w):
    rows = [r for r in w.h.db.outbound() if "Waiting for Shelly's review" in r["text"]]
    assert len(rows) == 1, [r["text"] for r in w.h.db.outbound()]
    return rows[0]


def confirm_row(w):
    (row,) = [r for r in w.h.db.outbound() if "without a review?" in r["text"]]
    return row


async def details_of(w, row) -> str:
    """Task 0143: the confirm card is plain; [Details] posts branch, commit, risk and files."""
    (d,) = [b for b in buttons(row) if b["text"] == "Details"]
    n = len(w.h.db.outbound())
    assert await w.press(d["callback_data"]) == "processed"
    (posted,) = w.h.db.outbound()[n:]
    return posted["text"]


def buttons(row):
    return [b for line in json.loads(row["reply_markup"])["inline_keyboard"] for b in line]


# ---- the reviewer is the other identity; self-review is refused ---------------------------------


def test_cross_review_by_the_other_identity_and_approved_notice(world):
    p3.test_happy_path_author_then_other_worker_reviews_then_auto_merge(world)
    texts = world.topic_texts()
    assert any(t.startswith("🐬 Pilot: 🐢 Shelly approved “") for t in texts), texts
    assert world.evidence("SELECT evidence, reviewer_agent FROM merge_record") == [
        ("agent_review", "mini-worker")
    ]
    assert world.evidence("SELECT COUNT(*) FROM owner_approval") == [(0,)]


def test_self_review_refused_and_no_fallback(world):
    author, tr = to_waiting(world)
    sha = tr["head_sha"]
    # the author advertises review but never gets its own change; nothing merges by itself
    for _ in range(3):
        world.h.service.advance_pipeline()
        assert author.run_once() is None
    assert world.h.db.task(tr["review_task_id"])["status"] == "queued"
    # the author cannot even create the review branch (gateway update hook, review S2), so it
    # cannot lock the real reviewer out; harbor-merge finds no review branch
    git("fetch", "-q", "origin", cwd=world.gw.work, env=world.gw.env())
    rb = "review/" + tr["branch"][len("task/") :]
    r = world.gw.push(f"{sha}:refs/heads/{rb}", agent="macbook-worker", via_ssh=True)
    assert r.returncode != 0 and "author cannot create its review branch" in r.stderr
    with pytest.raises(MergeDenied, match="no review branch"):
        world.merge.record_review(REPO, tr["branch"], sha, "approve", "macbook-worker", "self")
    with pytest.raises(MergeDenied, match="no review on exactly"):
        world.merge.merge(REPO, tr["branch"], sha)
    assert world.main() == world.main0


# ---- waiting + owner override ---------------------------------------------------------------------


async def test_waiting_notice_then_owner_override_merges_with_owner_evidence(world):
    _author, tr = to_waiting(world)
    sha, branch = tr["head_sha"], tr["branch"]
    row = waiting_notice(world)
    assert "(Mac mini asleep or offline)" in row["text"] and row["message_thread_id"] == p3.PROJECT_THREAD
    (b,) = buttons(row)
    assert b["text"] == "Approve without review" and b["callback_data"] == override_data(tr["track_id"], sha)
    # once per head sha, not every round
    world.h.service.advance_pipeline()
    waiting_notice(world)
    # step 1: the press only asks for the confirm (nothing recorded in harbor yet)
    assert await world.press(b["callback_data"]) == "processed"
    assert world.answers()[-1].startswith("Checking the change")
    assert world.evidence("SELECT COUNT(*) FROM owner_approval") == [(0,)]
    conf = confirm_row(world)
    assert "low risk" in conf["text"] and "No agent reviewed" in conf["text"] and branch not in conf["text"]
    details = await details_of(world, conf)
    for needle in (f"Branch: {branch}", f"Commit: {sha}", "docs/notes.md"):
        assert needle in details, needle
    ap = world.h.db.approval_requests(tr["track_id"], "pending")[0]
    assert ap["kind"] == "owner_override"
    yes, cancel, _details = buttons(conf)
    assert (yes["text"], cancel["text"]) == ("Merge without review", "Cancel")
    assert yes["callback_data"] == callback_data(ap["approval_id"], "o", ap["action_hash"])
    # a second press while the confirm waits does not create another
    assert await world.press(b["callback_data"]) == "processed"
    assert "already waiting" in world.answers()[-1]
    # step 2: confirm -> owner approval recorded by harbor-merge, review cancelled, merged
    assert await world.press(yes["callback_data"]) == "processed"
    assert world.answers()[-1].startswith("Approved without review")
    assert world.main() == sha
    t = world.track()
    assert t["state"] == "merged" and t["merged_sha"] == sha
    assert world.h.db.task(tr["review_task_id"])["status"] == "cancelled"
    ((by, reason, osha, created, consumed),) = world.evidence(
        "SELECT decided_by, reason, sha, created_at, consumed_at FROM owner_approval"
    )
    assert (by, reason, osha) == (f"telegram:{AUTH}", "owner override", sha) and created and consumed
    # visibly distinct from an agent review: no review/test rows, merge_record says so
    assert world.evidence("SELECT COUNT(*) FROM review") == [(0,)]
    assert world.evidence("SELECT COUNT(*) FROM test_run") == [(0,)]
    assert world.evidence("SELECT reviewer_agent, author_agent, evidence FROM merge_record") == [
        (f"telegram:{AUTH}", "macbook-worker", "owner_override")
    ]
    assert any(
        "you approved it without an agent review" in x for x in world.topic_texts()
    )


def test_waiting_notice_when_the_reviewer_goes_offline_after_assignment(world):
    _author, _reviewer, _sha = p3.run_to_review(world)
    tr = world.track()
    assert tr["waiting_notice_sha"] is None
    assert any("🐢 Shelly reviews and tests it now (never the author)" in t for t in world.topic_texts())
    world.h.clock.advance(world.h.cfg.heartbeat_timeout_s + 1)  # Shelly stops heartbeating
    world.h.service.advance_pipeline()
    waiting_notice(world)
    assert world.track()["waiting_notice_sha"] == tr["head_sha"]
    world.h.service.advance_pipeline()
    waiting_notice(world)  # still exactly one


async def test_override_refused_for_non_owner_and_group_chat(world):
    _author, tr = to_waiting(world)
    data = override_data(tr["track_id"], tr["head_sha"])
    assert await world.press(data, user_id=STRANGER) == "rejected"
    assert await world.press(data, chat_type="group") == "rejected"
    assert world.h.service.approval_callback(STRANGER, STRANGER, "private", data) == ("Not allowed.", False)
    assert world.h.db.track(tr["track_id"])["override_sha"] is None
    # a confirm pressed by someone else is refused too
    assert await world.press(data) == "processed"
    ap = world.h.db.approval_requests(tr["track_id"], "pending")[0]
    yes = callback_data(ap["approval_id"], "o", ap["action_hash"])
    assert world.h.service.approval_callback(STRANGER, STRANGER, "private", yes) == ("Not allowed.", False)
    # the merge-approval buttons do not work on an override confirm, nor 'o' on a merge approval
    wrong = callback_data(ap["approval_id"], "a", ap["action_hash"])
    assert "does not match" in world.h.service.approval_callback(AUTH, AUTH, "private", wrong)[0]
    assert world.main() == world.main0 and world.evidence("SELECT COUNT(*) FROM owner_approval") == [(0,)]


async def test_override_cancel_keeps_waiting_and_reviewer_still_decides(world):
    _author, tr = to_waiting(world)
    assert await world.press(override_data(tr["track_id"], tr["head_sha"])) == "processed"
    _yes, cancel, _details = buttons(confirm_row(world))
    assert await world.press(cancel["callback_data"]) == "processed"
    assert world.answers()[-1].startswith("Cancelled")
    assert world.track()["state"] == "reviewing" and world.main() == world.main0
    # Shelly wakes up: the normal cross-review merges it
    reviewer = world.worker(MINI_TOKEN)
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert world.main() == tr["head_sha"]
    assert world.evidence("SELECT evidence FROM merge_record") == [("agent_review",)]


async def test_override_refused_once_the_review_started(world):
    _author, tr = to_waiting(world)
    assert await world.press(override_data(tr["track_id"], tr["head_sha"])) == "processed"
    ap = world.h.db.approval_requests(tr["track_id"], "pending")[0]
    world.worker(MINI_TOKEN)  # registers (online)
    lease = world.h.client(MINI_TOKEN).post("/v1/lease/next").json()["task"]
    assert lease["kind"] == "review"
    text, run = world.h.service.approval_callback(
        AUTH, AUTH, "private", callback_data(ap["approval_id"], "o", ap["action_hash"])
    )
    assert "already started" in text and run is False
    assert world.h.db.approval_request(ap["approval_id"])["status"] == "stale"
    assert world.main() == world.main0 and world.track()["state"] == "reviewing"


async def test_override_is_stale_after_a_new_push(world):
    author, tr = to_waiting(world)
    data = override_data(tr["track_id"], tr["head_sha"])
    with world.h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=1")
    assert world.h.db.retry_task(1, actor=f"telegram:{AUTH}")[0]
    assert author.run_once()["status"] == "completed"
    assert world.track()["head_sha"] != tr["head_sha"]
    assert await world.press(data) == "processed"
    assert "moved on" in world.answers()[-1]
    assert world.main() == world.main0


async def test_high_risk_owner_override_shows_risk_and_merges(world):
    _author, tr = to_waiting(world, "please edit scripts/tool.sh")
    assert await world.press(override_data(tr["track_id"], tr["head_sha"])) == "processed"
    conf = confirm_row(world)
    assert "high risk" in conf["text"]
    assert "scripts/tool.sh (scripts/**)" in await details_of(world, conf)
    yes, _cancel, _details = buttons(conf)
    assert await world.press(yes["callback_data"]) == "processed"
    assert world.main() == tr["head_sha"]
    # the owner override stood in for the high-risk approval: no separate approval row
    assert world.evidence("SELECT COUNT(*) FROM approval") == [(0,)]
    assert world.evidence("SELECT evidence FROM merge_record") == [("owner_override",)]


async def test_owner_override_through_the_ssh_door(ssh_world):  # noqa: F811
    await test_waiting_notice_then_owner_override_merges_with_owner_evidence(ssh_world)
    assert any("record-owner-approval" in " ".join(c) for c in ssh_world.merge.calls)


# ---- harbor-merge: the owner approval as evidence ------------------------------------------------


def hm(w, *args):
    return subprocess.run([PY, str(p3.MERGE), *args], capture_output=True, text=True, env=w.gw.env())


def test_harbor_merge_owner_approval_rules(world):
    _author, tr = to_waiting(world)
    sha, branch = tr["head_sha"], tr["branch"]
    # only an allowed human approver: never a worker identity or another telegram user
    for who in ("mini-worker", "macbook-worker", f"telegram:{STRANGER}", "coordinator"):
        r = hm(world, "record-owner-approval", REPO, branch, sha, who)
        assert r.returncode == 1 and "not an allowed human approver" in r.stderr, (who, r.stderr)
    # abbreviated or unknown flags are usage errors locally too (allow_abbrev=False)
    for flags in (["--ttl", "60"], ["--reason", "x"], ["--deny"]):
        r = hm(world, "record-owner-approval", REPO, branch, sha, f"telegram:{AUTH}", *flags)
        assert r.returncode == 2, flags
    # an owner approval for another commit does not count for this one
    other = world.main0
    r = hm(world, "record-owner-approval", REPO, branch, other, f"telegram:{AUTH}")
    assert r.returncode == 1 and "binds the current tip only" in r.stderr
    with pytest.raises(MergeDenied, match="no review on exactly"):
        world.merge.merge(REPO, branch, sha)
    # expired: not evidence
    r = hm(world, "record-owner-approval", REPO, branch, sha, f"telegram:{AUTH}", "--ttl-seconds", "1")
    assert r.returncode == 0, r.stderr
    con = sqlite3.connect(str(world.gw.data / "agent.sqlite"))
    con.execute("UPDATE owner_approval SET expires_at='2000-01-01T00:00:00Z'")
    con.commit()
    con.close()
    with pytest.raises(MergeDenied, match="expired"):
        world.merge.merge(REPO, branch, sha)
    # evaluate --no-review reports what would merge without writing evidence
    ev = world.merge.evaluate(REPO, branch, sha, no_review=True)
    assert ev["evidence"] == "none" and ev["files"] == ["docs/notes.md"] and ev["risk"] == "low"
    with pytest.raises(MergeDenied):
        world.merge.evaluate(REPO, branch, sha)
    # a valid one merges, once
    rec = world.merge.record_owner_approval(REPO, branch, sha, f"telegram:{AUTH}", 600)
    assert rec["reason"] == "owner override"
    res = world.merge.merge(REPO, branch, sha)
    assert res["evidence"] == "owner_override" and res["owner_approval_id"] == rec["owner_approval_id"]
    assert world.main() == sha


# ---- the merge door: exact flags only --------------------------------------------------------------

_BASE = "agent-harbor-sandbox task/1-x " + "a" * 40


@pytest.mark.parametrize(
    "command",
    [
        f"harbor-merge record-owner-approval {_BASE} telegram:1 --ttl 60",  # abbreviation
        f"harbor-merge record-owner-approval {_BASE} telegram:1 --ttl-second 60",
        f"harbor-merge record-owner-approval {_BASE} telegram:1 --ttl-seconds=60",
        f"harbor-merge record-owner-approval {_BASE} telegram:1 --reason x",
        f"harbor-merge record-owner-approval {_BASE} telegram:1 --deny",
        f"harbor-merge record-owner-approval {_BASE} telegram:1 --output-f /dev/zero",
        f"harbor-merge record-owner-approval {_BASE} telegram:1 --ttl-seconds --deny",
        f"harbor-merge evaluate {_BASE} --no-rev",
        f"harbor-merge evaluate {_BASE} --no-review=1",
        f"harbor-merge evaluate {_BASE} --no",
        f"harbor-merge record-owner {_BASE} telegram:1",
    ],
)
def test_door_refuses_abbreviated_or_unknown_override_flags(ssh_world, command):  # noqa: F811
    r = run_door(ssh_world, command)
    assert r.returncode == 1 and "denied" in r.stderr, r.stderr
    assert ssh_world.gw.audit()[-1][3] == "denied"


def test_door_allows_exactly_the_new_client_flags():
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("harbor_shell_0024", str(GATEWAY / "harbor-shell"))
    spec = importlib.util.spec_from_loader("harbor_shell_0024", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    assert mod.parse_merge(f"harbor-merge record-owner-approval {_BASE} telegram:1 --ttl-seconds 60")
    assert mod.parse_merge(f"harbor-merge evaluate {_BASE} --no-review")


# ---- who writes: default author per project; folder projects -------------------------------------


def test_default_author_per_project_and_hints(world):
    svc, db = world.h.service, world.h.db
    p = db.project(REPO)
    assert p["home_agent"] == "mini-worker"
    # a home agent without the dev capability is not binding (it would never take the task)
    assert svc.dev_author(p, "fix the flaky test") is None
    world.worker(MINI_TOKEN)
    world.worker(MACBOOK_TOKEN)
    assert svc.dev_author(p, "fix the flaky test") == "mini-worker"
    assert svc.dev_author(p, "inky: fix the flaky test") == "macbook-worker"
    assert svc.dev_author(p, "fine-tune a lora adapter") == "macbook-worker"
    db.set_home_agent(REPO, "macbook-worker")
    assert svc.dev_author(db.project(REPO), "fix the flaky test") == "macbook-worker"
    # agent-harbor itself is a codable project, written by Shelly by default
    ah = db.project("agent-harbor")
    assert ah["gateway_repo"] == "agent-harbor" and ah["home_agent"] == "mini-worker"
    # a /dev in the project topic goes to the home agent (queued with a note while it is offline)
    db.set_home_agent(REPO, "mini-worker")
    tid = svc.submit_dev(AUTH, p3.PROJECT_THREAD, REPO, "please edit docs/a.md", 9001)
    assert db.task(tid)["target_agent"] == "mini-worker"


def test_dev_on_a_folder_project_gets_a_clear_reply(world):
    db, svc = world.h.db, world.h.service
    with db.tx() as c:
        db.save_topic(
            AUTH,
            "projdir:macbook-worker:sample-app",
            41,
            "sample-app · MacBook Pro",
            "macbook-worker",
        )
        c.execute(
            "INSERT INTO project_binding (scope, machine, name, path, chat_id, message_thread_id, topic_key,"
            " created_by, created_at) VALUES ('personal','macbook-worker','sample-app',"
            "'/Users/laptopowner/Projects/sample-app',?,41,'projdir:macbook-worker:sample-app','t',?)",
            (AUTH, db.now()),
        )
    assert svc.submit_dev(AUTH, 41, "fix", "the bug in the loader", 9100) is None
    text = db.outbound()[-1]["text"]
    assert "sample-app is a project folder on the MacBook Pro, not a harbor repo" in text
    assert "agent-harbor-sandbox" in text and "agent-harbor," in text
    assert svc.submit_dev(AUTH, None, "nope", "x", 9101) is None
    assert "is not registered; no task created. It is not a harbor repo" in db.outbound()[-1]["text"]


# ---- the worker plists turn dev + review on --------------------------------------------------------


def test_worker_plists_enable_dev_and_review_not_local():
    mini = plistlib.loads((ROOT / "launchd/mini/com.agentharbor.worker.plist").read_bytes())
    env = mini["EnvironmentVariables"]
    # review 2026-10-27: off in the repo; install-mini.sh --enable-dev turns them on (deploy ordering)
    assert env["HARBOR_DEV_ENABLED"] == env["HARBOR_REVIEW_ENABLED"] == "0"
    assert env["HARBOR_GATEWAY_HOST"] == "harbor@localhost"  # 127.0.0.1 is not in known_hosts (B2)
    assert "HARBOR_LOCAL_ENABLED" not in env
    mac = (ROOT / "launchd/com.agentharbor.worker.plist").read_text()
    mac_env = plistlib.loads(mac.replace("__HOME__", "/Users/x").encode())["EnvironmentVariables"]
    assert mac_env["HARBOR_DEV_ENABLED"] == mac_env["HARBOR_REVIEW_ENABLED"] == "1"
    assert mac_env["HARBOR_GATEWAY_HOST"] == "harbor@mac-mini.local,harbor@100.64.0.10"
    assert "__GATEWAY_HOST__" not in mac
    assert "/opt/homebrew/bin" in mac_env["PATH"].split(":")  # uv lives there on the MacBook
    assert "HARBOR_LOCAL_ENABLED" not in mac_env
