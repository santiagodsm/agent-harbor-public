"""harbor-merge: main only advances with complete, identity-bound evidence on the exact sha."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from conftest import GATEWAY, PY, git

MERGE = GATEWAY / "harbor-merge"
AUTHOR = "macbook-worker"
REVIEWER = "mini-worker"
BRANCH = "task/7-feature"
REVIEW_BRANCH = "review/7-feature"  # convention: task/<id>-<slug> -> review/<id>-<slug>
APPROVER = "telegram:1000000001"  # default human approver allowlist


def hm(harbor, *args, **extra_env):
    env = harbor.env(**extra_env)
    return subprocess.run([PY, str(MERGE), *args], env=env, capture_output=True, text=True)


def ok(r):
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def main_sha(harbor):
    return git("rev-parse", "refs/heads/main", cwd=harbor.bare).stdout.strip()


def write(harbor, path, text="x\n"):
    p = Path(harbor.work) / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git("add", path, cwd=harbor.work)
    git("commit", "-q", "-m", path, cwd=harbor.work)
    return git("rev-parse", "HEAD", cwd=harbor.work).stdout.strip()


def agent_db(harbor):
    return sqlite3.connect(str(harbor.data / "agent.sqlite"))


def merge_audit(harbor):
    con = agent_db(harbor)
    rows = con.execute("SELECT action, decision, reason FROM merge_audit ORDER BY id").fetchall()
    con.close()
    return rows


@pytest.fixture
def setup(harbor):
    """main on the bare repo; author pushed a task branch and opened a change."""
    assert harbor.push("main", agent="coordinator").returncode == 0
    git("checkout", "-q", "-b", "feature", "main", cwd=harbor.work)
    sha = write(harbor, "src/app.py")
    assert harbor.push("HEAD:%s" % BRANCH, agent=AUTHOR, via_ssh=True).returncode == 0
    ok(hm(harbor, "open-change", "sandbox", BRANCH, "--task-id", "7"))
    return sha


def publish_review(harbor, sha, agent=REVIEWER):
    """The reviewer publishes its verdict branch at exactly sha through the gateway."""
    return harbor.push("%s:refs/heads/%s" % (sha, REVIEW_BRANCH), agent=agent, via_ssh=True,
                       extra_args=("--force",))


def evidence(harbor, sha, verdict="approve", result="pass"):
    assert publish_review(harbor, sha).returncode == 0
    out = ok(hm(harbor, "record-review", "sandbox", BRANCH, sha, verdict, "--findings", "lgtm"))
    assert out["reviewer_agent"] == REVIEWER
    out = ok(hm(harbor, "record-test", "sandbox", BRANCH, sha, result, "uv run pytest -q"))
    assert out["agent"] == REVIEWER


def merge(harbor, sha):
    return hm(harbor, "sandbox", BRANCH, sha)


def test_happy_path_merges_and_main_advances(harbor, setup):
    sha = setup
    before = main_sha(harbor)
    evidence(harbor, sha)
    out = ok(merge(harbor, sha))
    assert out["merged"] and out["risk"] == "low" and out["previous_main"] == before
    assert main_sha(harbor) == sha
    con = agent_db(harbor)
    assert con.execute("SELECT state FROM change_request").fetchone() == ("merged",)
    assert con.execute("SELECT repo, sha, previous_main, reviewer_agent, author_agent FROM merge_record"
                       ).fetchone() == ("sandbox", sha, before, REVIEWER, AUTHOR)
    con.close()
    assert merge_audit(harbor)[-1][:2] == ("merge", "allowed")
    # the push went through the update hook as the local coordinator
    assert ("coordinator", 0, "refs/heads/main", "allowed") in [r[:4] for r in harbor.audit()]


def test_open_change_author_comes_from_branch_owner(harbor, setup):
    con = agent_db(harbor)
    assert con.execute("SELECT author_agent, task_id FROM change_request").fetchone() == (AUTHOR, "7")
    con.close()
    git("checkout", "-q", "-b", "other", "main", cwd=harbor.work)
    write(harbor, "other.txt")
    assert harbor.push("HEAD:task/8-x", agent=AUTHOR, via_ssh=True).returncode == 0
    r = hm(harbor, "open-change", "sandbox", "task/8-x", "--author", REVIEWER)
    assert r.returncode == 1 and "not the branch owner" in r.stderr
    r = hm(harbor, "open-change", "sandbox", "task/9-never-pushed")
    assert r.returncode == 1 and "no gateway owner" in r.stderr
    assert merge_audit(harbor)[-1][:2] == ("open-change", "denied")


def test_happy_path_with_named_reviewer_matching_owner(harbor, setup):
    sha = setup
    assert publish_review(harbor, sha).returncode == 0
    ok(hm(harbor, "record-review", "sandbox", BRANCH, sha, "approve", "--reviewer", REVIEWER))
    ok(hm(harbor, "record-test", "sandbox", BRANCH, sha, "pass", "pytest", "--agent", REVIEWER))
    out = ok(merge(harbor, sha))
    assert out["reviewer_agent"] == REVIEWER and out["author_agent"] == AUTHOR
    assert main_sha(harbor) == sha
    assert ("sandbox", "refs/heads/" + REVIEW_BRANCH, REVIEWER) in harbor.owners()


def test_reviewer_named_without_review_branch_rejected(harbor, setup):
    # REVIEWER is a known gateway identity (it pushed elsewhere) but owns no review branch here
    git("checkout", "-q", "-b", "elsewhere", "main", cwd=harbor.work)
    assert harbor.push("HEAD:review/0-warmup", agent=REVIEWER, via_ssh=True).returncode == 0
    for name in (REVIEWER, "evil-agent", "coordinator"):
        r = hm(harbor, "record-review", "sandbox", BRANCH, setup, "approve", "--reviewer", name)
        assert r.returncode == 1 and "no review branch review/7-feature" in r.stderr
    r = hm(harbor, "record-review", "sandbox", BRANCH, setup, "approve")
    assert r.returncode == 1 and "no review branch" in r.stderr
    r = hm(harbor, "record-test", "sandbox", BRANCH, setup, "pass", "pytest")
    assert r.returncode == 1 and "no review branch" in r.stderr
    assert merge_audit(harbor)[-1][:2] == ("record-test", "denied")


def test_claimed_reviewer_not_owner_rejected(harbor, setup):
    assert publish_review(harbor, setup).returncode == 0
    for name in ("evil-agent", "coordinator", AUTHOR):
        r = hm(harbor, "record-review", "sandbox", BRANCH, setup, "approve", "--reviewer", name)
        assert r.returncode == 1 and "is not the owner" in r.stderr


def test_review_branch_tip_not_sha_rejected(harbor, setup):
    sha = setup
    assert publish_review(harbor, main_sha(harbor)).returncode == 0
    r = hm(harbor, "record-review", "sandbox", BRANCH, sha, "approve")
    assert r.returncode == 1 and "tip" in r.stderr and "!= reviewed sha" in r.stderr
    # evidence recorded at the right tip, then the reviewer moves its branch: merge is refused
    evidence(harbor, sha)
    assert publish_review(harbor, main_sha(harbor)).returncode == 0
    r = merge(harbor, sha)
    assert r.returncode == 1 and "!= reviewed sha" in r.stderr
    assert main_sha(harbor) != sha


def test_review_branch_owned_by_author_rejected(harbor, setup):
    sha = setup
    # the update hook refuses the author's review branch (review S2); simulate one that got there
    # anyway (another route): the reviewer pushes it, then the claim is rewritten to the author
    r = publish_review(harbor, sha, agent=AUTHOR)
    assert r.returncode != 0 and "author cannot create its review branch" in r.stderr
    assert publish_review(harbor, sha).returncode == 0
    gw = sqlite3.connect(str(harbor.data / "gateway.sqlite"))
    gw.execute("UPDATE branch_owner SET agent=? WHERE ref=?", (AUTHOR, "refs/heads/" + REVIEW_BRANCH))
    gw.commit()
    gw.close()
    r = hm(harbor, "record-review", "sandbox", BRANCH, sha, "approve")
    assert r.returncode == 1 and "owned by the author" in r.stderr
    r = hm(harbor, "record-test", "sandbox", BRANCH, sha, "pass", "pytest")
    assert r.returncode == 1 and "owned by the author" in r.stderr
    # the other worker cannot take over the author's review branch either
    r = publish_review(harbor, main_sha(harbor))
    assert r.returncode != 0 and "branch owned by %s" % AUTHOR in r.stderr


def test_forged_review_row_not_matching_branch_owner_rejected(harbor, setup):
    sha = setup
    assert publish_review(harbor, sha).returncode == 0
    con = agent_db(harbor)
    con.execute("INSERT INTO review (change_id, sha, reviewer_agent, verdict, created_at)"
                " VALUES (1, ?, 'other-worker', 'approve', '2026-01-01T00:00:00Z')", (sha,))
    con.execute("INSERT INTO test_run (change_id, sha, agent, command, passed, created_at)"
                " VALUES (1, ?, 'other-worker', 'pytest', 1, '2026-01-01T00:00:00Z')", (sha,))
    con.commit()
    con.close()
    r = merge(harbor, sha)
    assert r.returncode == 1 and "review row names other-worker" in r.stderr
    assert main_sha(harbor) != sha


def test_reviewer_equals_author_rejected(harbor, setup):
    sha = setup
    r = hm(harbor, "record-review", "sandbox", BRANCH, sha, "approve", "--reviewer", AUTHOR)
    assert r.returncode == 1 and "no review branch" in r.stderr
    # even if a self-review row is forced into the database, the merge gate rejects it
    con = agent_db(harbor)
    con.execute("INSERT INTO review (change_id, sha, reviewer_agent, verdict, created_at)"
                " VALUES (1, ?, ?, 'approve', '2026-01-01T00:00:00Z')", (sha, AUTHOR))
    con.execute("INSERT INTO test_run (change_id, sha, agent, command, passed, created_at)"
                " VALUES (1, ?, ?, 'pytest', 1, '2026-01-01T00:00:00Z')", (sha, AUTHOR))
    con.commit()
    con.close()
    r = merge(harbor, sha)
    assert r.returncode == 1 and "self-review rejected" in r.stderr
    assert main_sha(harbor) != sha


def test_review_on_older_sha_rejected_after_new_push(harbor, setup):
    old = setup
    evidence(harbor, old)
    new = write(harbor, "src/more.py")
    assert harbor.push("HEAD:%s" % BRANCH, agent=AUTHOR, via_ssh=True).returncode == 0
    r = merge(harbor, old)
    assert r.returncode == 1 and "branch tip" in r.stderr
    r = merge(harbor, new)
    assert r.returncode == 1 and "no review on exactly" in r.stderr
    assert main_sha(harbor) not in (old, new)


def test_failing_test_run_rejected(harbor, setup):
    evidence(harbor, setup, result="fail")
    r = merge(harbor, setup)
    assert r.returncode == 1 and "failed" in r.stderr


def test_later_failing_run_overrides_earlier_pass(harbor, setup):
    evidence(harbor, setup)
    ok(hm(harbor, "record-test", "sandbox", BRANCH, setup, "fail", "uv run pytest -q"))
    r = merge(harbor, setup)
    assert r.returncode == 1 and "failed" in r.stderr


def test_request_changes_rejected(harbor, setup):
    evidence(harbor, setup, verdict="request_changes")
    r = merge(harbor, setup)
    assert r.returncode == 1 and "request_changes" in r.stderr


def test_test_run_by_non_reviewer_rejected(harbor, setup):
    assert publish_review(harbor, setup).returncode == 0
    ok(hm(harbor, "record-review", "sandbox", BRANCH, setup, "approve"))
    r = hm(harbor, "record-test", "sandbox", BRANCH, setup, "pass", "pytest", "--agent", AUTHOR)
    assert r.returncode == 1 and "is not the owner" in r.stderr
    # a test_run forced in under another agent does not count either
    con = agent_db(harbor)
    con.execute("INSERT INTO test_run (change_id, sha, agent, command, passed, created_at)"
                " VALUES (1, ?, ?, 'pytest', 1, '2026-01-01T00:00:00Z')", (setup, AUTHOR))
    con.commit()
    con.close()
    r = merge(harbor, setup)
    assert r.returncode == 1 and "by the reviewer" in r.stderr


def test_non_fast_forward_rejected(harbor, setup):
    sha = setup
    evidence(harbor, sha)
    # main moves on independently (coordinator), so main is no longer an ancestor of sha
    git("checkout", "-q", "main", cwd=harbor.work)
    write(harbor, "hotfix.txt")
    assert harbor.push("main", agent="coordinator").returncode == 0
    r = merge(harbor, sha)
    assert r.returncode == 1 and "rebase required" in r.stderr
    assert merge_audit(harbor)[-1][2].startswith("rebase required")


def test_branch_tip_not_sha_rejected(harbor, setup):
    sha = setup
    evidence(harbor, sha)
    r = merge(harbor, main_sha(harbor))
    assert r.returncode == 1 and "branch tip" in r.stderr
    r = merge(harbor, "not-a-sha")
    assert r.returncode == 1 and "40-character" in r.stderr


def test_no_change_request_rejected(harbor, setup):
    r = hm(harbor, "sandbox", "task/99-none", setup)
    assert r.returncode == 1 and "no open change_request" in r.stderr


def high_risk_change(harbor):
    sha = write(harbor, "launchd/com.agentharbor.x.plist")
    assert harbor.push("HEAD:%s" % BRANCH, agent=AUTHOR, via_ssh=True).returncode == 0
    evidence(harbor, sha)
    return sha


def test_high_risk_without_approval_rejected(harbor, setup):
    sha = high_risk_change(harbor)
    r = merge(harbor, sha)
    assert r.returncode == 1 and "high risk" in r.stderr and "launchd/" in r.stderr
    assert main_sha(harbor) != sha


def test_high_risk_with_valid_approval_merges_and_consumes(harbor, setup):
    sha = high_risk_change(harbor)
    ok(hm(harbor, "record-approval", "sandbox", BRANCH, sha, APPROVER, "--ttl-seconds", "600"))
    out = ok(merge(harbor, sha))
    assert out["risk"] == "high" and out["approval_id"] == 1
    assert main_sha(harbor) == sha
    con = agent_db(harbor)
    consumed, ahash = con.execute("SELECT consumed_at, action_hash FROM approval").fetchone()
    con.close()
    assert consumed is not None
    expected = hashlib.sha256(("sandbox\0%s\0%s" % (BRANCH, sha)).encode()).hexdigest()
    assert ahash == expected == hm(harbor, "action-hash", "sandbox", BRANCH, sha).stdout.strip()


def test_expired_approval_rejected(harbor, setup):
    sha = high_risk_change(harbor)
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    con = agent_db(harbor)
    ahash = hm(harbor, "action-hash", "sandbox", BRANCH, sha).stdout.strip()
    con.execute("INSERT INTO approval (change_id, sha, action_hash, expires_at, decided_by, decision)"
                " VALUES (1, ?, ?, ?, ?, 'approve')", (sha, ahash, past, APPROVER))
    con.commit()
    con.close()
    r = merge(harbor, sha)
    assert r.returncode == 1 and "expired" in r.stderr


def test_mismatched_action_hash_rejected(harbor, setup):
    sha = high_risk_change(harbor)
    con = agent_db(harbor)
    con.execute("INSERT INTO approval (change_id, sha, action_hash, expires_at, decided_by, decision)"
                " VALUES (1, ?, ?, '2999-01-01T00:00:00Z', ?, 'approve')", (sha, "0" * 64, APPROVER))
    con.commit()
    con.close()
    r = merge(harbor, sha)
    assert r.returncode == 1 and "action_hash mismatch" in r.stderr


def test_reused_approval_rejected(harbor, setup):
    sha = high_risk_change(harbor)
    ok(hm(harbor, "record-approval", "sandbox", BRANCH, sha, APPROVER))
    ok(merge(harbor, sha))
    # a new change on the same branch name tries to reuse the consumed approval
    second = write(harbor, "gateway/extra.py")
    assert harbor.push("HEAD:%s" % BRANCH, agent=AUTHOR, via_ssh=True).returncode == 0
    ok(hm(harbor, "open-change", "sandbox", BRANCH))
    evidence(harbor, second)
    con = agent_db(harbor)
    con.execute("UPDATE approval SET change_id=2, sha=?, action_hash=?", (
        second, hm(harbor, "action-hash", "sandbox", BRANCH, second).stdout.strip()))
    con.commit()
    con.close()
    r = merge(harbor, second)
    assert r.returncode == 1 and "already consumed" in r.stderr
    assert main_sha(harbor) == sha


def test_failed_push_leaves_approval_unconsumed(harbor, setup):
    sha = high_risk_change(harbor)
    ok(hm(harbor, "record-approval", "sandbox", BRANCH, sha, APPROVER))
    # make the receiving side refuse the push after all evidence checks have passed
    hook = harbor.bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused-by-test >&2\nexit 1\n")
    hook.chmod(0o700)
    r = merge(harbor, sha)
    assert r.returncode == 1 and "push to refs/heads/main rejected" in r.stderr
    con = agent_db(harbor)
    assert con.execute("SELECT consumed_at FROM approval").fetchone() == (None,)
    assert con.execute("SELECT state FROM change_request").fetchone() == ("open",)
    assert con.execute("SELECT count(*) FROM merge_record").fetchone() == (0,)
    con.close()


def test_merge_over_ssh_env_rejected(harbor, setup):
    evidence(harbor, setup)
    r = hm(harbor, "sandbox", BRANCH, setup, HARBOR_VIA_SSH="1")
    assert r.returncode == 1 and "cannot run over ssh" in r.stderr


def test_worker_push_to_main_still_denied_by_hook(harbor, setup):
    evidence(harbor, setup)
    ok(merge(harbor, setup))
    write(harbor, "sneaky.txt")
    r = harbor.push("HEAD:main", agent=AUTHOR, via_ssh=True)
    assert r.returncode != 0 and "only the coordinator may update refs/heads/main" in r.stderr
    assert main_sha(harbor) == setup


def test_glob_semantics():
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("harbor_merge", str(MERGE))
    spec = importlib.util.spec_from_loader("harbor_merge", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    import re

    def m(pattern, path):
        return re.match(mod.glob_to_regex(pattern), path, re.IGNORECASE) is not None

    assert m("**/migrations/**", "migrations/001.sql")
    assert m("**/migrations/**", "app/db/migrations/001.sql")
    assert not m("**/migrations/**", "app/migrations.py")
    assert m("**/*secret*", "config/MySecret.txt")
    assert m("**/*.plist", "com.x.plist") and m("**/*.plist", "a/b/com.x.plist")
    assert m("launchd/**", "launchd/a/b") and not m("launchd/**", "src/launchd/a")
    assert not m("gateway/*", "gateway/hooks/update") and m("gateway/**", "gateway/hooks/update")


def test_gateway_db_without_wal_side_files_still_validates(harbor, setup):
    """macOS's system SQLite cannot open a WAL db with mode=ro when -wal/-shm are absent; the
    reviewer derivation must still work (and stay read-only)."""
    sha = setup
    assert publish_review(harbor, sha).returncode == 0
    gw = harbor.data / "gateway.sqlite"
    con = sqlite3.connect(str(gw))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    for side in ("-wal", "-shm"):
        p = Path(str(gw) + side)
        if p.exists():
            p.unlink()
    out = ok(hm(harbor, "record-review", "sandbox", BRANCH, sha, "approve"))
    assert out["reviewer_agent"] == REVIEWER
    con = sqlite3.connect(str(gw))
    assert con.execute("SELECT COUNT(*) FROM branch_owner").fetchone()[0] == 2
    con.close()


def test_record_test_stores_counts_and_upgrades_an_old_test_run_table(harbor, setup):
    """test_run predates the passed/failed/skipped columns: harbor-merge adds them in place."""
    sha = setup
    con = agent_db(harbor)
    con.executescript(
        "CREATE TABLE IF NOT EXISTS change_request (change_id INTEGER PRIMARY KEY);"
        "DROP TABLE IF EXISTS test_run;"
        "CREATE TABLE test_run (run_id INTEGER PRIMARY KEY AUTOINCREMENT, change_id INTEGER NOT NULL,"
        " sha TEXT NOT NULL, agent TEXT NOT NULL, command TEXT NOT NULL,"
        " passed INTEGER NOT NULL CHECK (passed IN (0, 1)), output_hash TEXT, created_at TEXT NOT NULL);"
    )
    con.close()
    assert publish_review(harbor, sha).returncode == 0
    out = ok(hm(harbor, "record-test", "sandbox", BRANCH, sha, "pass", "uv run pytest -q",
                "--passed-count", "370", "--skipped-count", "31", "--failed-count", "0"))
    assert (out["passed_count"], out["failed_count"], out["skipped_count"]) == (370, 0, 31)
    ok(hm(harbor, "record-test", "sandbox", BRANCH, sha, "pass", "pytest"))  # counts optional
    r = hm(harbor, "record-test", "sandbox", BRANCH, sha, "pass", "pytest", "--skipped-count", "-1")
    assert r.returncode == 1 and "counts" in r.stderr
    con = agent_db(harbor)
    rows = con.execute(
        "SELECT passed, passed_count, failed_count, skipped_count FROM test_run ORDER BY run_id"
    ).fetchall()
    con.close()
    assert rows == [(1, 370, 0, 31), (1, None, None, None)]


def test_abbreviated_output_file_is_not_accepted(harbor, setup, tmp_path):
    """Review fix 1: argparse prefix matching must not turn --output-f into --output-file."""
    secret = tmp_path / "secret"
    secret.write_text("x")
    for flag in ("--output-f", "--output-fi", "--output-h"):
        r = hm(harbor, "record-test", "sandbox", BRANCH, setup, "pass", "pytest", flag, str(secret))
        assert r.returncode == 2 and "unrecognized arguments" in r.stderr, (flag, r.stderr)
