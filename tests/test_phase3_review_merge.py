"""Phase 3: coordinator-driven review, test and merge with Telegram approvals.

Offline, end to end: two workers (fake claude, each with its own state dirs and gateway key), a
local authoritative bare repo with the real harbor-shell + update/post-receive hooks, the real
gateway/harbor-merge run by the coordinator through agent_harbor.merge_gate, one agent.sqlite
shared by the coordinator and harbor-merge (as on the mini), and a fake Telegram transport.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from conftest import GATEWAY, PY, Harbor, git
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, STRANGER, Harness
from telegram import Update

from agent_harbor.coordinator.review import callback_data
from agent_harbor.merge_gate import HarborMergeClient, MergeDenied, action_hash
from agent_harbor.worker import runner_review
from agent_harbor.worker.daemon import WorkerDaemon

REPO = "agent-harbor-sandbox"
MERGE = GATEWAY / "harbor-merge"
TEST_CMD = "/bin/sh run-tests.sh"
PROJECT_THREAD, ALERTS_THREAD = 7, 9
AGENTS = {MACBOOK_TOKEN: "macbook-worker", MINI_TOKEN: "mini-worker"}


class World:
    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp
        (tmp / "gw").mkdir()
        self.gw = Harbor(tmp / "gw", repo=REPO)
        (self.gw.work / "run-tests.sh").write_text(
            'if [ -e FAIL ]; then echo "1 failed, 2 passed in 0.01s"; exit 1; fi\n'
            'echo "3 passed, 1 skipped in 0.01s"\n'
        )
        git("add", "run-tests.sh", cwd=self.gw.work)
        git("commit", "-q", "-m", "tests", cwd=self.gw.work)
        assert self.gw.push("main", agent="coordinator").returncode == 0
        self.main0 = self.main()
        # the coordinator's agent.sqlite IS harbor-merge's (HARBOR_DATA_DIR), as on the mini
        self.h = Harness(tmp / "coord", home=tmp / "gw")
        assert self.h.cfg.data_dir == self.gw.data
        menv = {k: v for k, v in self.gw.env().items() if k.startswith("HARBOR_")}
        self.merge = HarborMergeClient(MERGE, env=menv)
        self.h.service.merge = self.merge
        self.h.db.set_test_command(REPO, TEST_CMD)
        self.h.db.save_topic(AUTH, "project:" + REPO, PROJECT_THREAD, "Project: " + REPO, None)
        self.h.db.save_topic(AUTH, "alerts", ALERTS_THREAD, "Alerts & Approvals", None)
        self.conv = self.h.db.conversation_for(AUTH, PROJECT_THREAD, "project:" + REPO, "Project", None)
        self.log = tmp / "claude-calls.jsonl"
        monkeypatch.setenv("FAKE_CLAUDE_LOG", str(self.log))
        monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp / "caf.log"))
        for k in ("FAKE_CLAUDE_VERSION", "FAKE_REVIEW_VERDICT", "FAKE_REVIEW_FINDING", "FAKE_REVIEW_TESTS"):
            monkeypatch.delenv(k, raising=False)
        self.keys = {a: tmp / f"state-{a}" / "agent-harbor-worker" for a in AGENTS.values()}
        self.ssh = self._fake_ssh()
        self._uid = 10_000

    def _fake_ssh(self) -> Path:
        """ssh stand-in: the key given with -i decides the agent (authorized_keys forced command)."""
        script = self.tmp / "fake-gw-ssh"
        env = {k: v for k, v in self.gw.env().items() if k.startswith("HARBOR_")}
        env.update(PATH="/usr/bin:/bin", HOME=str(self.tmp))
        keys = {str(p): a for a, p in self.keys.items()}
        script.write_text(
            f"#!{PY}\n"
            "import os, sys\n"
            f"KEYS = {json.dumps(keys)}\n"
            f"ENV = {json.dumps(env)}\n"
            "a = sys.argv[1:]\n"
            "if '-G' in a: sys.exit(1)\n"
            "key, rest, i = None, [], 0\n"
            "while i < len(a):\n"
            "    if a[i] == '-i': key = a[i + 1]; i += 2; continue\n"
            "    if a[i] in ('-o', '-p', '-l'): i += 2; continue\n"
            "    rest.append(a[i]); i += 1\n"
            "agent = KEYS.get(key or '')\n"
            "if agent is None:\n"
            "    sys.stderr.write('Permission denied (publickey).\\n'); sys.exit(255)\n"
            "env = dict(ENV, SSH_ORIGINAL_COMMAND=rest[-1])\n"
            f"os.execve('{PY}', ['{PY}', '{GATEWAY / 'harbor-shell'}', agent], env)\n"
        )
        script.chmod(0o700)
        return script

    def worker(self, token: str, review=True, dev=True) -> WorkerDaemon:
        agent = AGENTS[token]
        state = self.tmp / f"state-{agent}"
        cfg = self.h.worker_cfg(
            dev_enabled=dev,
            review_enabled=review,
            workspaces_root=state / "conversations",
            journal_path=state / "journal.sqlite",
            dev_root=state / "agent-workspaces",
            git_config_path=state / "worker.gitconfig",
            ssh_key=self.keys[agent],
            git_ssh_command=f"{self.ssh} -i {self.keys[agent]} -o IdentitiesOnly=yes -o BatchMode=yes",
        )
        d = WorkerDaemon(cfg, self.h.client(token))
        d.register()
        return d

    def dev(self, objective: str, author: str = "macbook-worker") -> int:
        return self.h.db.create_task(
            self.conv["conversation_id"], objective, author, kind="dev", project=REPO
        )

    def main(self) -> str:
        return git("--git-dir", str(self.gw.bare), "rev-parse", "refs/heads/main").stdout.strip()

    def tip(self, ref: str) -> str | None:
        r = git("--git-dir", str(self.gw.bare), "rev-parse", "--verify", "-q", ref, check=False)
        return r.stdout.strip() or None

    def track(self):
        rows = self.h.db.tracks()
        assert len(rows) == 1
        return rows[0]

    def evidence(self, sql: str) -> list[tuple]:
        con = sqlite3.connect(str(self.gw.data / "agent.sqlite"))
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def topic_texts(self, thread: int = PROJECT_THREAD) -> list[str]:
        return [r["text"] for r in self.h.db.outbound() if r["message_thread_id"] == thread]

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text().splitlines() if '"-p"' in x]

    async def press(self, data: str, user_id: int = AUTH, chat_type: str = "private") -> str:
        self._uid += 1
        u = Update.de_json(
            {
                "update_id": self._uid,
                "callback_query": {
                    "id": f"cb{self._uid}",
                    "chat_instance": "ci",
                    "data": data,
                    "from": {"id": user_id, "is_bot": False, "first_name": "U"},
                    "message": {
                        "message_id": 5,
                        "date": 0,
                        "chat": {"id": user_id, "type": chat_type},
                        "text": "x",
                    },
                },
            },
            self.h.bot,
        )
        return await self.h.gw.handle_update(u)

    def answers(self) -> list[str]:
        return [d.get("text") for e, d in self.h.bot.calls if e == "answerCallbackQuery"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def run_to_review(world, objective="please edit docs/notes.md"):
    """author (MacBook) implements and pushes; the coordinator opens the change and assigns the review."""
    author, reviewer = world.worker(MACBOOK_TOKEN), world.worker(MINI_TOKEN)
    world.dev(objective)
    res = author.run_once()
    assert res["status"] == "completed", world.h.db.task(1)["error"]
    sha = world.h.db.task(1)["commit_sha"]
    assert world.h.service.advance_pipeline() == 1
    return author, reviewer, sha


# ---- the happy path -------------------------------------------------------------------------------


def test_happy_path_author_then_other_worker_reviews_then_auto_merge(world):
    author, reviewer, sha = run_to_review(world)
    tr = world.track()
    assert tr["state"] == "reviewing" and tr["author_agent"] == "macbook-worker" and tr["head_sha"] == sha
    review = world.h.db.task(tr["review_task_id"])
    assert review["kind"] == "review" and review["exclude_agent"] == "macbook-worker"
    assert review["review_sha"] == sha and review["target_agent"] is None
    assert world.evidence("SELECT author_agent, task_id, state FROM change_request") == [
        ("macbook-worker", "1", "open")
    ]
    assert author.run_once() is None  # the author never gets its own review
    assert reviewer.run_once()["status"] == "completed", world.h.db.task(2)["error"]
    # the reviewer worked on exactly that sha in its own worktree review-<id>
    wt = reviewer.cfg.dev_root / REPO / "worktrees" / "review-0002"
    assert git("rev-parse", "HEAD", cwd=wt).stdout.strip() == sha
    assert world.tip("refs/heads/review/0001-please-edit-docs-notes-md") == sha
    assert ("agent-harbor-sandbox", "refs/heads/review/0001-please-edit-docs-notes-md", "mini-worker") in (
        world.gw.owners()
    )
    (call,) = [c for c in world.calls() if "--json-schema" in c["argv"]]
    a = call["argv"]
    assert a[a.index("--model") + 1] == "opus" and call["cwd"] == str(wt)
    assert json.loads(a[a.index("--json-schema") + 1]) == runner_review.VERDICT_SCHEMA
    # no sandbox (2026-10-26): full access except the edit tools, audited
    assert a[a.index("--disallowedTools") + 1] == "Edit,Write,NotebookEdit"
    assert "--dangerously-skip-permissions" in a and "--restricted" not in a and "--allowedTools" not in a
    assert "sandbox" not in json.loads(a[a.index("--settings") + 1])
    assert world.main() == world.main0  # nothing merged before the coordinator evaluates
    assert world.h.service.advance_pipeline() == 1
    assert world.main() == sha
    tr = world.track()
    assert tr["state"] == "merged" and tr["merged_sha"] == sha and tr["risk"] == "low"
    # evidence: review + test run by the reviewer (identity from the gateway), merge record
    assert world.evidence("SELECT sha, reviewer_agent, verdict FROM review") == [
        (sha, "mini-worker", "approve")
    ]
    ((tsha, tagent, tcmd, passed, ohash, *counts),) = world.evidence(
        "SELECT sha, agent, command, passed, output_hash, passed_count, failed_count, skipped_count"
        " FROM test_run"
    )
    assert (tsha, tagent, tcmd, passed) == (sha, "mini-worker", TEST_CMD, 1) and len(ohash) == 64
    assert counts == [3, 0, 1]  # parsed from the summary line of run-tests.sh
    assert world.evidence("SELECT sha, reviewer_agent, author_agent FROM merge_record") == [
        (sha, "mini-worker", "macbook-worker")
    ]
    assert world.evidence("SELECT state FROM change_request") == [("merged",)]
    # task 0143: plain words (the request, not the branch or sha) in his view
    assert any(
        "Merged “please edit docs/notes.md”" in t and ": 3 passed, 1 skipped)" in t and "task/" not in t
        for t in world.topic_texts()
    ), world.topic_texts()
    # the push to main went through the update hook as the local coordinator
    assert ("coordinator", 0, "refs/heads/main", "allowed") in [r[:4] for r in world.gw.audit()]
    # the drill's view (coordinator evidence, worker token): both participants may read it
    for token in (MACBOOK_TOKEN, MINI_TOKEN):
        ev = world.h.client(token).get("/v1/tasks/1/evidence").json()
        ch = ev["change"]
        assert ch["state"] == "merged" and ch["merged_sha"] == sha and ch["merge_messages"] == 1
        assert ch["gate"]["merge_record"] == [
            {
                "sha": sha,
                "previous_main": world.main0,
                "reviewer_agent": "mini-worker",
                "author_agent": "macbook-worker",
            }
        ]
        assert [r["agent_id"] for r in ch["reviews"]] == ["mini-worker"]
        assert ev["participants"] == ["macbook-worker", "mini-worker"]
    # workers pick up main on their next task: a new dev task starts from the merged main
    world.dev("please edit docs/second.md")
    assert author.run_once()["status"] == "completed"
    assert world.h.db.task(3)["base_sha"] == sha


def test_author_never_assigned_as_reviewer(world):
    author, _reviewer, sha = run_to_review(world)
    tr = world.track()
    # at the queue: the author is excluded even though it advertises review
    assert world.h.db.has_capability("macbook-worker", "review")
    assert world.h.db.lease_next("macbook-worker", 60) is None
    assert author.run_once() is None
    assert world.h.db.task(tr["review_task_id"])["status"] == "queued"
    with pytest.raises(ValueError):
        world.h.db.create_task(
            world.conv["conversation_id"],
            "x",
            "macbook-worker",
            kind="review",
            project=REPO,
            branch=tr["branch"],
            exclude_agent="macbook-worker",
            review_sha=sha,
        )
    # the review runner refuses on its own if it were ever handed its own change
    res = runner_review.run_review_task(
        author.cfg, {"agent_id": "macbook-worker", "review": {"author_agent": "macbook-worker"}}, "x"
    )
    assert not res.ok and "author" in res.error
    # the gateway refuses the author's review branch (review S2, 2026-10-27), and harbor-merge
    # has no review to record
    git("fetch", "-q", "origin", cwd=world.gw.work, env=world.gw.env())
    r = world.gw.push(
        f"{sha}:refs/heads/review/0001-please-edit-docs-notes-md", agent="macbook-worker", via_ssh=True
    )
    assert r.returncode != 0 and "author cannot create its review branch" in r.stderr
    with pytest.raises(MergeDenied, match="no review branch"):
        world.merge.record_review(REPO, tr["branch"], sha, "approve", "macbook-worker", "self")
    assert world.main() == world.main0


def test_reviewer_unavailable_is_queued_never_waived(world):
    author = world.worker(MACBOOK_TOKEN)
    world.dev("please edit docs/notes.md")
    assert author.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    tr = world.track()
    assert tr["state"] == "reviewing"
    # 2026-10-27: the waiting notice names the reviewer and its machine (never a self-review)
    assert any(
        "Waiting for Shelly's review (Mac mini asleep or offline)" in t and "Nothing merges until" in t
        for t in world.topic_texts()
    )
    for _ in range(3):
        world.h.service.advance_pipeline()
        assert author.run_once() is None
    assert world.h.db.task(tr["review_task_id"])["status"] == "queued"
    assert world.main() == world.main0 and world.evidence("SELECT COUNT(*) FROM review") == [(0,)]
    # the other worker comes online later: the review runs then, and only then the merge
    reviewer = world.worker(MINI_TOKEN)
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert world.main() == tr["head_sha"]


# ---- failing tests, stale reviews ----------------------------------------------------------------


def test_failing_tests_no_review_branch_no_merge(world):
    author, reviewer, sha = run_to_review(world, "please edit FAIL")
    assert reviewer.run_once()["status"] == "completed"
    rep = world.h.db.review_report_for_task(world.track()["review_task_id"])
    assert rep["tests_passed"] == 0 and rep["verdict"] == "request_changes" and rep["test_exit_code"] == 1
    assert rep["review_branch_pushed"] == 0
    assert world.tip("refs/heads/review/0001-please-edit-fail") is None
    world.h.service.advance_pipeline()
    tr = world.track()
    assert tr["state"] == "changes_requested" and world.main() == world.main0
    assert world.evidence("SELECT COUNT(*) FROM review") == [(0,)]
    assert world.evidence("SELECT COUNT(*) FROM test_run") == [(0,)]
    with pytest.raises(MergeDenied):
        world.merge.merge(REPO, tr["branch"], sha)
    follow = world.h.db.task(3)
    assert follow["kind"] == "dev" and follow["target_agent"] == "macbook-worker"
    assert follow["branch"] == tr["branch"] and "failed (exit 1)" in follow["prompt"]


def test_stale_review_after_new_push_never_merges(world):
    author, reviewer, sha_a = run_to_review(world)
    assert reviewer.run_once()["status"] == "completed"  # approve, review branch at A
    # the author pushes B on the same branch before the coordinator evaluates A
    with world.h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=1")
    assert world.h.db.retry_task(1, actor=f"telegram:{AUTH}")[0]
    assert author.run_once()["status"] == "completed"
    sha_b = world.h.db.task(1)["commit_sha"]
    assert sha_b != sha_a and world.tip("refs/heads/task/0001-please-edit-docs-notes-md") == sha_b
    tr = world.track()
    assert tr["head_sha"] == sha_b and tr["state"] == "opening"
    assert any("earlier reviews and approvals no longer count" in t for t in world.topic_texts())
    world.h.service.advance_pipeline()
    assert world.main() == world.main0  # A was reviewed, but A is no longer the branch tip
    with pytest.raises(MergeDenied, match="tip"):
        world.merge.merge(REPO, tr["branch"], sha_a)
    tr = world.track()
    assert tr["state"] == "reviewing" and tr["review_task_id"] == 3
    assert world.h.db.task(3)["review_sha"] == sha_b
    # a review that was still running when B landed is void too: its lease is gone
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert world.main() == sha_b
    assert world.evidence("SELECT sha FROM merge_record") == [(sha_b,)]


def test_review_running_when_new_push_lands_is_superseded(world):
    author, reviewer, sha_a = run_to_review(world)
    lease = world.h.client(MINI_TOKEN).post("/v1/lease/next").json()["task"]
    assert lease["kind"] == "review" and lease["review"]["sha"] == sha_a
    with world.h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=1")
    world.h.db.retry_task(1, actor=f"telegram:{AUTH}")
    assert author.run_once()["status"] == "completed"
    r = world.h.client(MINI_TOKEN).post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={
            "fencing_token": lease["fencing_token"],
            "status": "completed",
            "result": "ok",
            "review": {
                "sha": sha_a,
                "branch": lease["branch"],
                "verdict": "approve",
                "tests_passed": True,
                "test_command": TEST_CMD,
                "review_branch": "review/0001-please-edit-docs-notes-md",
                "review_branch_pushed": True,
            },
        },
    )
    assert r.status_code == 409  # cancelled: superseded by the new push
    world.h.service.advance_pipeline()
    assert world.main() == world.main0


# ---- high risk: Telegram approvals ----------------------------------------------------------------


def to_approval(world):
    author, reviewer, sha = run_to_review(world, "please edit scripts/tool.sh")
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    tr = world.track()
    assert tr["state"] == "awaiting_approval" and world.main() == world.main0
    (ap,) = world.h.db.approval_requests(tr["track_id"])
    return author, reviewer, sha, tr, ap


async def test_high_risk_asks_for_approval_with_the_harbor_merge_hash(world):
    _a, _r, sha, tr, ap = to_approval(world)
    branch = tr["branch"]
    cli = subprocess.run(
        [PY, str(MERGE), "action-hash", REPO, branch, sha], capture_output=True, text=True, env=world.gw.env()
    ).stdout.strip()
    assert (
        ap["action_hash"]
        == cli
        == action_hash(REPO, branch, sha)
        == world.merge.action_hash(REPO, branch, sha)
    )
    assert ap["status"] == "pending" and ap["sha"] == sha
    assert ap["expires_at"] == "2026-10-26T12:00:00.000000Z"  # 24 h by default
    (row,) = [r for r in world.h.db.outbound() if r["kind"] == "approval"]
    assert row["message_thread_id"] == PROJECT_THREAD
    text = row["text"]
    # task 0143: the card is plain words; no branch, commit, task or approval number
    assert "Ready to merge “please edit scripts/tool.sh”" in text and "1 file" in text
    for hidden in (branch, sha[:12], "Task: 0001", "#1", "task/"):
        assert hidden not in text, hidden
    markup = json.loads(row["reply_markup"])
    buttons = [b for line in markup["inline_keyboard"] for b in line]
    assert [b["text"] for b in buttons] == ["Approve", "Reject", "Request changes", "Details"]
    # [Details] posts the full card (what the plain card leaves out); it decides nothing
    n = len(world.h.db.outbound())
    assert await world.press(callback_data(ap["approval_id"], "d", cli)) == "processed"
    details = world.h.db.outbound()[n:]
    assert len(details) == 1 and world.h.db.approval_request(ap["approval_id"])["status"] == "pending"
    for needle in (
        f"Project: {REPO}",
        "Task: 0001",
        f"Branch: {branch}",
        f"Commit: {sha}",
        "Files changed (1)",
        "scripts/tool.sh",
        "scripts/** ",
        "Expires: 2026-10-26 12:00 UTC",
    ):
        assert needle.strip() in details[0]["text"], needle
    assert [b["callback_data"] for b in buttons] == [
        f"ah:{ap['approval_id']}:{x}:{cli[:40]}" for x in ("a", "r", "c", "d")
    ]
    assert any("A merge waits for your OK" in t for t in world.topic_texts(ALERTS_THREAD))
    # delivered with the inline keyboard on the message
    await world.h.gw.flush_outbox()
    (sent,) = [d for d in world.h.bot.sent() if d["text"].startswith("🐬 Pilot: Ready to merge")]
    assert sent["message_thread_id"] == PROJECT_THREAD and "reply_markup" in sent
    assert "tests passed (3 passed, 1 skipped)" in sent["text"]
    # Approve: record-approval by telegram:1000000001, then the merge, once
    assert await world.press(buttons[0]["callback_data"]) == "processed"
    assert world.answers()[-1].startswith("Approved")
    assert world.main() == sha
    assert world.track()["state"] == "merged"
    assert world.h.db.approval_request(ap["approval_id"])["status"] == "merged"
    ((by, dec, consumed, h),) = world.evidence(
        "SELECT decided_by, decision, consumed_at, action_hash FROM approval"
    )
    assert (by, dec, h) == ("telegram:1000000001", "approve", cli) and consumed is not None


async def test_approval_by_wrong_user_or_chat_is_rejected(world):
    _a, _r, sha, _tr, ap = to_approval(world)
    data = callback_data(ap["approval_id"], "a", ap["action_hash"])
    assert await world.press(data, user_id=STRANGER) == "rejected"
    assert await world.press(data, chat_type="group") == "rejected"
    # the coordinator re-validates even if a gateway bug let one through
    assert world.h.service.approval_callback(STRANGER, STRANGER, "private", data) == ("Not allowed.", False)
    assert world.h.service.approval_callback(AUTH, -100, "supergroup", data) == ("Not allowed.", False)
    world.h.service.advance_pipeline()
    assert world.h.db.approval_request(ap["approval_id"])["status"] == "pending"
    assert world.main() == world.main0 and world.evidence("SELECT COUNT(*) FROM approval") == [(0,)]
    rejected = world.h.db.query("SELECT actor FROM audit_event WHERE result='rejected'")
    assert {"telegram:111222333"} <= {r["actor"] for r in rejected}


async def test_expired_approval_is_rejected(world):
    _a, _r, _sha, tr, ap = to_approval(world)
    world.h.clock.advance(24 * 3600 + 1)
    assert await world.press(callback_data(ap["approval_id"], "a", ap["action_hash"])) == "processed"
    assert "expired" in world.answers()[-1]
    world.h.service.advance_pipeline()
    assert world.main() == world.main0
    assert world.h.db.approval_request(ap["approval_id"])["status"] == "expired"
    assert world.track()["state"] == "blocked"
    assert world.evidence("SELECT COUNT(*) FROM approval") == [(0,)]


async def test_expired_approval_found_by_the_pipeline(world):
    _a, _r, _sha, tr, ap = to_approval(world)
    world.h.clock.advance(24 * 3600 + 1)
    world.h.service.advance_pipeline()
    assert world.h.db.approval_request(ap["approval_id"])["status"] == "expired"
    assert any(
        "merge approval for “" in t and "expired; nothing was merged" in t for t in world.topic_texts()
    )
    assert await world.press(callback_data(ap["approval_id"], "a", ap["action_hash"])) == "processed"
    assert "already expired" in world.answers()[-1] and world.main() == world.main0


async def test_approval_is_single_use_and_hash_bound(world):
    _a, _r, sha, tr, ap = to_approval(world)
    forged = callback_data(ap["approval_id"], "a", "f" * 64)
    assert await world.press(forged) == "processed"
    assert "does not match" in world.answers()[-1] and world.main() == world.main0
    good = callback_data(ap["approval_id"], "a", ap["action_hash"])
    assert await world.press(good) == "processed"
    assert world.main() == sha
    for again in (good, callback_data(ap["approval_id"], "r", ap["action_hash"])):
        assert await world.press(again) == "processed"
        assert "already merged" in world.answers()[-1].lower()
    world.h.service.advance_pipeline()
    assert world.evidence("SELECT COUNT(*) FROM merge_record") == [(1,)]
    assert world.evidence("SELECT COUNT(*) FROM approval") == [(1,)]


async def test_approval_stale_when_branch_moved(world):
    author, _r, sha, tr, ap = to_approval(world)
    with world.h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=1")
    world.h.db.retry_task(1, actor=f"telegram:{AUTH}")
    assert author.run_once()["status"] == "completed"
    assert world.h.db.approval_request(ap["approval_id"])["status"] == "stale"
    assert await world.press(callback_data(ap["approval_id"], "a", ap["action_hash"])) == "processed"
    assert "already stale" in world.answers()[-1].lower()
    world.h.service.advance_pipeline()
    assert world.main() == world.main0


async def test_reject_and_request_changes_buttons(world):
    author, reviewer, sha, tr, ap = to_approval(world)
    assert await world.press(callback_data(ap["approval_id"], "c", ap["action_hash"])) == "processed"
    assert "the author fixes it next" in world.answers()[-1]
    assert world.h.db.approval_request(ap["approval_id"])["status"] == "changes_requested"
    tr = world.track()
    assert tr["state"] == "changes_requested" and world.main() == world.main0
    follow = world.h.db.task(3)
    assert follow["target_agent"] == "macbook-worker" and "Owner requested changes" in follow["prompt"]
    assert await world.press(callback_data(ap["approval_id"], "a", ap["action_hash"])) == "processed"
    assert "already changes_requested" in world.answers()[-1] and world.main() == world.main0


# ---- request_changes loop ---------------------------------------------------------------------------


def test_request_changes_loop_follow_up_then_merge(world, monkeypatch):
    monkeypatch.setenv("FAKE_REVIEW_VERDICT", "request_changes")
    monkeypatch.setenv("FAKE_REVIEW_FINDING", "please edit docs/fix.md with the missing section")
    author, reviewer, sha_a = run_to_review(world)
    assert reviewer.run_once()["status"] == "completed"
    assert world.tip("refs/heads/review/0001-please-edit-docs-notes-md") is None  # nothing published
    world.h.service.advance_pipeline()
    tr = world.track()
    assert tr["state"] == "changes_requested" and tr["round"] == 2
    follow = world.h.db.task(3)
    assert follow["target_agent"] == "macbook-worker" and follow["branch"] == tr["branch"]
    assert "please edit docs/fix.md" in follow["prompt"] and follow["track_id"] == tr["track_id"]
    assert reviewer.run_once() is None  # the follow-up is the author's, bound to it
    # the author continues the same branch in the same worktree and pushes B
    assert author.run_once()["status"] == "completed", world.h.db.task(3)["error"]
    sha_b = world.h.db.task(3)["commit_sha"]
    wt = author.cfg.dev_root / REPO / "worktrees" / "task-0001"
    assert (wt / "docs" / "fix.md").exists()
    assert git("rev-list", "--parents", "-n", "1", sha_b, cwd=wt).stdout.split()[1] == sha_a
    tr = world.track()
    assert tr["head_sha"] == sha_b and tr["state"] == "opening"
    monkeypatch.setenv("FAKE_REVIEW_VERDICT", "approve")
    monkeypatch.delenv("FAKE_REVIEW_FINDING")
    world.h.service.advance_pipeline()
    review2 = world.h.db.task(world.track()["review_task_id"])
    assert review2["review_sha"] == sha_b and review2["task_id"] == 4
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert world.main() == sha_b
    assert world.evidence("SELECT COUNT(*) FROM change_request") == [(1,)]
    assert world.evidence("SELECT sha, verdict FROM review") == [(sha_b, "approve")]


def test_follow_up_without_changes_blocks(world, monkeypatch):
    monkeypatch.setenv("FAKE_REVIEW_VERDICT", "request_changes")
    monkeypatch.setenv("FAKE_REVIEW_FINDING", "think harder")  # nothing the fake can edit
    author, reviewer, _sha = run_to_review(world)
    assert reviewer.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert author.run_once()["status"] == "completed"
    tr = world.track()
    assert tr["state"] == "blocked" and "made no changes" in tr["last_error"]
    assert world.main() == world.main0


# ---- Rule 1: the coordinator never runs claude ------------------------------------------------------


COORD_DIRS = (
    "agent_harbor/coordinator/",
    "agent_harbor/gateway/",
    "agent_harbor/db/",
    "agent_harbor/config.py",
)


async def test_coordinator_never_spawns_claude_only_harbor_merge(world, monkeypatch):
    spawned: list[tuple[list[str], bool]] = []
    real_popen = subprocess.Popen

    class Watch(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **kw):
            files = [f.filename for f in inspect.stack(0)]
            via_gate = any(f.endswith("agent_harbor/merge_gate.py") for f in files)
            from_coord = any(any(d in f for d in COORD_DIRS) for f in files)
            argv = [str(x) for x in (args if isinstance(args, (list, tuple)) else [args])]
            spawned.append((argv, via_gate or from_coord))
            if via_gate or from_coord:
                assert via_gate and argv[0] == str(MERGE), f"coordinator tried to start {argv[:2]}"
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Watch)
    _a, _r, sha, _tr, ap = to_approval(world)
    assert await world.press(callback_data(ap["approval_id"], "a", ap["action_hash"])) == "processed"
    assert world.main() == sha
    coord = [argv for argv, c in spawned if c]
    assert coord and {argv[0] for argv in coord} == {str(MERGE)}
    assert {argv[1] for argv in coord} >= {
        "open-change",
        "record-test",
        "record-review",
        "evaluate",
        "record-approval",
        REPO,
    }
    assert not any("claude" in " ".join(argv) for argv in coord)
    # the workers did run (fake) claude: that is where model work happens
    assert any(argv[0].endswith("fake_claude") for argv, c in spawned if not c)


def test_merge_client_refuses_anything_but_harbor_merge(tmp_path):
    for bad in ("/usr/bin/true", "harbor-merge", "/Users/x/.local/bin/claude", str(tmp_path / "claude")):
        with pytest.raises(ValueError):
            HarborMergeClient(bad)
    with pytest.raises(ValueError):
        HarborMergeClient(MERGE, env={"HARBOR_VIA_SSH": "1"})
    c = HarborMergeClient(MERGE)
    with pytest.raises(MergeDenied, match="not allowed"):
        c._run("shell")
    with pytest.raises(MergeDenied):
        c.merge("--upload-pack=x", "task/1-x", "0" * 40)
    with pytest.raises(MergeDenied):
        c.merge(REPO, "task/1-x", "HEAD")
    assert c.calls == []


def test_callback_data_fits_telegram_limit():
    d = callback_data(999_999_999, "c", "a" * 64)
    assert len(d.encode()) <= 64 and d.endswith("a" * 40)


# ---- two concurrent changes: main moves, the second is synced and re-reviewed; the drill's judge --


def two_concurrent_changes(world):
    mac, mini = world.worker(MACBOOK_TOKEN), world.worker(MINI_TOKEN)
    world.dev("please edit docs/a.md", author="macbook-worker")  # task 1
    world.dev("please edit docs/b.md", author="mini-worker")  # task 2
    assert mac.run_once()["status"] == "completed" and mini.run_once()["status"] == "completed"
    sha_a, sha_b = world.h.db.task(1)["commit_sha"], world.h.db.task(2)["commit_sha"]
    world.h.service.advance_pipeline()
    assert mini.run_once()["status"] == "completed"  # reviews A (task 3)
    assert mac.run_once()["status"] == "completed"  # reviews B (task 4)
    world.h.service.advance_pipeline()
    assert world.main() == sha_a  # A merged first; B is no longer a fast-forward of main
    tb = world.h.db.track(2)
    assert tb["state"] == "changes_requested" and tb["head_sha"] == sha_b
    sync = world.h.db.task(5)
    assert sync["sync_main"] == 1 and sync["target_agent"] == "mini-worker" and sync["branch"] == tb["branch"]
    assert any("Other changes landed first" in t for t in world.topic_texts())
    calls_before = len(world.calls())
    assert mini.run_once()["status"] == "completed", world.h.db.task(5)["error"]
    assert len(world.calls()) == calls_before  # a mechanical merge: no model run
    sha_m = world.h.db.task(5)["commit_sha"]
    parents = git("--git-dir", str(world.gw.bare), "rev-list", "--parents", "-n", "1", sha_m).stdout.split()
    assert parents[1:] == [sha_b, sha_a]  # merge commit on top of B: no rewrite, no force-push
    world.h.service.advance_pipeline()
    assert world.h.db.task(world.h.db.track(2)["review_task_id"])["review_sha"] == sha_m
    assert mac.run_once()["status"] == "completed"  # the re-review of the synced commit
    world.h.service.advance_pipeline()
    assert world.main() == sha_m and world.h.db.track(2)["state"] == "merged"
    return mac, mini, sha_a, sha_m


def test_main_moved_branch_is_synced_and_reviewed_again(world):
    two_concurrent_changes(world)
    assert world.evidence("SELECT sha, reviewer_agent FROM merge_record ORDER BY change_id") == [
        (world.h.db.track(1)["merged_sha"], "mini-worker"),
        (world.h.db.track(2)["merged_sha"], "macbook-worker"),
    ]


# ---- the review worker's own test run and the main-sync path use the dev git hardening -----------


def test_review_worktree_is_recreated_never_reused(world):
    """A /retry of a review must not run git in a worktree where model-written tests ran: a planted
    `.git` file or gitdir symlink is deleted with the worktree, which is created fresh."""
    _author, reviewer, sha = run_to_review(world)
    rid = world.track()["review_task_id"]
    wt = reviewer.cfg.dev_root / REPO / "worktrees" / f"review-{rid:04d}"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /nonexistent/evil\n")
    (wt / "leftover.txt").write_text("x")
    assert reviewer.run_once()["status"] == "completed", world.h.db.task(rid)["error"]
    assert not (wt / "leftover.txt").exists()
    assert git("rev-parse", "HEAD", cwd=wt).stdout.strip() == sha


def test_sync_main_refuses_planted_repo_config(world):
    """The "merge main into the branch" path runs the worker's own git in a worktree a model ran
    in: the same config/layout checks as a dev commit stop it before merging or pushing."""
    mac, mini = world.worker(MACBOOK_TOKEN), world.worker(MINI_TOKEN)
    world.dev("please edit docs/a.md", author="macbook-worker")
    world.dev("please edit docs/b.md", author="mini-worker")
    assert mac.run_once()["status"] == "completed" and mini.run_once()["status"] == "completed"
    sha_b = world.h.db.task(2)["commit_sha"]
    world.h.service.advance_pipeline()
    assert mini.run_once()["status"] == "completed" and mac.run_once()["status"] == "completed"
    world.h.service.advance_pipeline()
    assert world.h.db.task(5)["sync_main"] == 1
    marker = world.tmp / "hook-ran"
    hooks = world.tmp / "evil-hooks"
    hooks.mkdir()
    (hooks / "pre-merge-commit").write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    (hooks / "pre-merge-commit").chmod(0o755)
    repo = mini.cfg.dev_root / REPO / "repo.git"
    git("config", "--file", str(repo / "config"), "core.hooksPath", str(hooks))
    assert mini.run_once()["status"] == "failed"
    err = world.h.db.task(5)["error"]
    assert "core.hookspath" in err and "refusing" in err
    assert not marker.exists()
    assert world.tip(f"refs/heads/{world.h.db.track(2)['branch']}") == sha_b
