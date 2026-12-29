"""harbor-shell: the SSH forced command. Driven as a subprocess, and end to end through git."""

from __future__ import annotations

import subprocess

import pytest
from conftest import GATEWAY, PY, git


def run_shell(harbor, agent, original_command, extra_env=None):
    env = harbor.env()
    if original_command is not None:
        env["SSH_ORIGINAL_COMMAND"] = original_command
    env.pop("SSH_ORIGINAL_COMMAND", None) if original_command is None else None
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [PY, str(GATEWAY / "harbor-shell"), agent], env=env, capture_output=True, text=True,
        input="", timeout=30,
    )


@pytest.mark.parametrize(
    "command, reason",
    [
        ("", "no command"),
        (None, "no command"),
        ("bash", "command not allowed"),
        ("git-upload-pack 'sandbox'; rm -rf /", "command not allowed"),
        ("git-receive-pack '../repos/sandbox'", "invalid repository name"),
        ("git-upload-pack '/etc/passwd'", "invalid repository name"),
        ("git-upload-pack 'nope'", "unknown repository"),
        ("git-upload-pack 'sandbox' extra", "command not allowed"),
        ("scp -f file", "command not allowed"),
    ],
)
def test_denied_commands(harbor, command, reason):
    r = run_shell(harbor, "macbook-worker", command)
    assert r.returncode == 1
    assert "denied" in r.stderr and reason in r.stderr
    row = harbor.audit()[-1]
    assert row[0] == "macbook-worker" and row[1] == 1 and row[3] == "denied"


def test_coordinator_identity_rejected_over_ssh(harbor):
    r = run_shell(harbor, "coordinator", "git-upload-pack 'sandbox'")
    assert r.returncode == 1 and "coordinator identity" in r.stderr


def test_bad_agent_argument_rejected(harbor):
    r = subprocess.run(
        [PY, str(GATEWAY / "harbor-shell")], env=harbor.env(), capture_output=True, text=True
    )
    assert r.returncode == 1


def test_upload_pack_end_to_end_via_fake_ssh(harbor, fake_ssh):
    assert harbor.push("main", agent="coordinator").returncode == 0
    env = harbor.env()
    env["GIT_SSH_COMMAND"] = str(fake_ssh("macbook-worker"))
    r = git("ls-remote", "harbor@fake:sandbox.git", env=env, cwd=harbor.work)
    assert "refs/heads/main" in r.stdout


def test_receive_pack_end_to_end_enforces_policy(harbor, fake_ssh):
    env = harbor.env()
    env["GIT_SSH_COMMAND"] = str(fake_ssh("mini-worker"))
    git("remote", "add", "ssh", "harbor@fake:sandbox", cwd=harbor.work)
    denied = git("push", "ssh", "main", cwd=harbor.work, env=env, check=False)
    assert denied.returncode != 0 and "only the coordinator" in denied.stderr
    ok = git("push", "ssh", "main:task/7-ssh", cwd=harbor.work, env=env, check=False)
    assert ok.returncode == 0, ok.stderr
    assert harbor.owners() == [("sandbox", "refs/heads/task/7-ssh", "mini-worker")]
    # a different key (agent) cannot touch it
    env["GIT_SSH_COMMAND"] = str(fake_ssh("macbook-worker"))
    harbor.commit("c")
    other = git("push", "ssh", "main:task/7-ssh", cwd=harbor.work, env=env, check=False)
    assert other.returncode != 0 and "owned by mini-worker" in other.stderr
    rows = harbor.audit()
    assert all(row[1] == 1 for row in rows), "every ssh-path decision is marked via_ssh"
