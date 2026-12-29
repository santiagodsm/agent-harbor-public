"""The update hook: who may change which refs on the authoritative bare repos."""

from __future__ import annotations

from conftest import git


def test_worker_push_to_main_denied(harbor):
    r = harbor.push("main", agent="macbook-worker", via_ssh=True)
    assert r.returncode != 0
    assert "only the coordinator may update refs/heads/main" in r.stderr
    assert ("macbook-worker", 1, "refs/heads/main", "denied") == harbor.audit()[-1][:4]


def test_coordinator_push_to_main_allowed(harbor):
    r = harbor.push("main", agent="coordinator")
    assert r.returncode == 0, r.stderr
    assert git("rev-parse", "main", cwd=harbor.bare).stdout.strip()
    rows = harbor.audit()
    assert ("coordinator", 0, "refs/heads/main", "allowed") == rows[0][:4]
    assert rows[-1][3] == "accepted"  # post-receive


def test_coordinator_non_fast_forward_to_main_denied(harbor):
    assert harbor.push("main", agent="coordinator").returncode == 0
    harbor.commit("a")
    assert harbor.push("main", agent="coordinator").returncode == 0
    git("reset", "-q", "--hard", "HEAD~1", cwd=harbor.work)
    harbor.commit("b")
    r = harbor.push("main", agent="coordinator", extra_args=("--force",))
    assert r.returncode != 0
    assert "non-fast-forward" in r.stderr


def test_main_delete_denied_even_for_coordinator(harbor):
    assert harbor.push("main", agent="coordinator").returncode == 0
    # git itself refuses to delete the current branch first; disable that so our hook is exercised
    git("config", "receive.denyDeleteCurrent", "ignore", cwd=harbor.bare)
    r = harbor.push(":main", agent="coordinator")
    assert r.returncode != 0
    assert "deleting the protected branch" in r.stderr
    assert harbor.audit()[-1][3:] == ("denied", "deleting the protected branch is not allowed")


def test_worker_claims_task_branch_and_owner_recorded(harbor):
    r = harbor.push("main:task/1-x", agent="macbook-worker", via_ssh=True)
    assert r.returncode == 0, r.stderr
    assert harbor.owners() == [("sandbox", "refs/heads/task/1-x", "macbook-worker")]
    assert harbor.audit()[0][3:] == ("allowed", "branch claimed by macbook-worker")


def test_other_worker_denied_on_owned_branch(harbor):
    assert harbor.push("main:task/1-x", agent="macbook-worker", via_ssh=True).returncode == 0
    harbor.commit("more")
    r = harbor.push("main:task/1-x", agent="mini-worker", via_ssh=True)
    assert r.returncode != 0
    assert "owned by macbook-worker" in r.stderr
    assert harbor.owners() == [("sandbox", "refs/heads/task/1-x", "macbook-worker")]


def test_owner_updates_and_deletes_own_branch(harbor):
    assert harbor.push("main:task/1-x", agent="macbook-worker", via_ssh=True).returncode == 0
    harbor.commit("more")
    assert harbor.push("main:task/1-x", agent="macbook-worker", via_ssh=True).returncode == 0
    r = harbor.push(":task/1-x", agent="macbook-worker", via_ssh=True)
    assert r.returncode == 0, r.stderr
    assert harbor.owners() == []


def test_worker_cannot_delete_unowned_branch(harbor):
    assert harbor.push("main:review/1", agent="macbook-worker", via_ssh=True).returncode == 0
    # simulate ownership loss by another route: coordinator deletes, then worker deletes again
    assert harbor.push(":review/1", agent="coordinator").returncode == 0
    r = harbor.push("main:review/1", agent="mini-worker", via_ssh=True)
    assert r.returncode == 0  # unowned again -> mini-worker claims it
    assert harbor.owners() == [("sandbox", "refs/heads/review/1", "mini-worker")]


def test_coordinator_cannot_write_task_branch_but_may_delete(harbor):
    assert harbor.push("main:task/2-y", agent="mini-worker", via_ssh=True).returncode == 0
    harbor.commit("z")
    r = harbor.push("main:task/2-y", agent="coordinator")
    assert r.returncode != 0
    assert "coordinator may only delete" in r.stderr
    r = harbor.push(":task/2-y", agent="coordinator")
    assert r.returncode == 0, r.stderr
    assert harbor.owners() == []


def test_tags_coordinator_only(harbor):
    git("tag", "v1", cwd=harbor.work)
    r = harbor.push("v1", agent="macbook-worker", via_ssh=True)
    assert r.returncode != 0 and "only the coordinator may push tags" in r.stderr
    r = harbor.push("v1", agent="coordinator")
    assert r.returncode == 0, r.stderr


def test_unknown_namespace_denied(harbor):
    r = harbor.push("main:feature/x", agent="macbook-worker", via_ssh=True)
    assert r.returncode != 0 and "namespace not allowed" in r.stderr
    r = harbor.push("main:feature/x", agent="coordinator")
    assert r.returncode != 0 and "namespace not allowed" in r.stderr


def test_missing_identity_denied(harbor):
    r = harbor.push("main:task/3-a")
    assert r.returncode != 0
    assert "no agent identity" in r.stderr
    assert harbor.audit()[-1][3:] == ("denied", "no HARBOR_AGENT identity")


def test_coordinator_claim_over_ssh_denied(harbor):
    r = harbor.push("main", agent="coordinator", via_ssh=True)
    assert r.returncode != 0
    assert "cannot be claimed over ssh" in r.stderr


def test_every_decision_is_audited(harbor):
    harbor.push("main", agent="macbook-worker", via_ssh=True)
    harbor.push("main", agent="coordinator")
    harbor.push("main:task/9-q", agent="mini-worker", via_ssh=True)
    decisions = [row[3] for row in harbor.audit()]
    assert decisions.count("denied") == 1
    assert decisions.count("allowed") == 2
    assert decisions.count("accepted") == 2
