"""WP1 merge path: the coordinator (miniowner) reaches harbor-merge (harbor) through an SSH key
pinned to `harbor-shell coordinator-merge`. Offline: a fake ssh plays sshd + authorized_keys."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
import test_phase3_review_merge as p3
from conftest import GATEWAY, PY

from agent_harbor import merge_gate
from agent_harbor.config import CoordinatorConfig
from agent_harbor.merge_gate import HarborMergeClient, MergeDenied


def fake_sshd(world, key) -> str:
    """ssh stand-in: only `key` is authorized, with the forced command harbor-shell coordinator-merge."""
    script = world.tmp / "fake-coord-ssh"
    env = {k: v for k, v in world.gw.env().items() if k.startswith("HARBOR_")}
    env.update(PATH="/usr/bin:/bin", HOME=str(world.tmp))
    script.write_text(
        f"#!{PY}\n"
        "import os, sys\n"
        f"ENV = {json.dumps(env)}\n"
        "a = sys.argv[1:]\n"
        "key, rest, i = None, [], 0\n"
        "while i < len(a):\n"
        "    if a[i] == '-i': key = a[i + 1]; i += 2; continue\n"
        "    if a[i] in ('-o', '-F'): i += 2; continue\n"
        "    if a[i] in ('-T', '--'): i += 1; continue\n"
        "    rest.append(a[i]); i += 1\n"
        f"if key != {str(key)!r} or rest[0] != 'harbor@127.0.0.1' or len(rest) != 2:\n"
        "    sys.stderr.write('Permission denied (publickey).\\n'); sys.exit(255)\n"
        "env = dict(ENV, SSH_ORIGINAL_COMMAND=rest[1])\n"
        f"os.execve('{PY}', ['{PY}', '{GATEWAY / 'harbor-shell'}', 'coordinator-merge'], env)\n"
    )
    script.chmod(0o700)
    return str(script)


@pytest.fixture
def ssh_world(tmp_path, monkeypatch):
    w = p3.World(tmp_path, monkeypatch)
    key = tmp_path / "coordinator-merge"
    key.write_text("not a real key")
    monkeypatch.setattr(merge_gate, "SSH", fake_sshd(w, key))
    w.merge = HarborMergeClient(p3.MERGE, via="ssh", ssh_key=key, known_hosts=tmp_path / "kh")
    w.h.service.merge = w.merge
    return w


def test_happy_path_merges_through_the_ssh_door(ssh_world):
    p3.test_happy_path_author_then_other_worker_reviews_then_auto_merge(ssh_world)
    rows = ssh_world.gw.audit()
    assert any(r[0] == "coordinator-merge" and r[3] == "allowed" for r in rows)


async def test_high_risk_approval_through_the_ssh_door(ssh_world):
    await p3.test_high_risk_asks_for_approval_with_the_harbor_merge_hash(ssh_world)


def test_ssh_argv_quotes_every_argument(tmp_path):
    c = HarborMergeClient(p3.MERGE, via="ssh", ssh_key=tmp_path / "k", known_hosts=tmp_path / "kh")
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    orig = merge_gate.subprocess.run
    merge_gate.subprocess.run = fake_run
    try:
        c.record_review("sandbox", "task/1-x", "a" * 40, "approve", "mini-worker", "it's; $(rm -rf /)")
    finally:
        merge_gate.subprocess.run = orig
    argv = calls[0]
    assert argv[0] == merge_gate.SSH and "BatchMode=yes" in argv and "StrictHostKeyChecking=yes" in argv
    assert argv[-3:-1] == ["harbor@127.0.0.1", "--"]
    assert argv[-1].startswith("harbor-merge record-review sandbox task/1-x ")
    assert "'it'\"'\"'s; $(rm -rf /)'" in argv[-1]  # one quoted argument, no shell meaning


def test_sudo_transport_and_config_wiring(tmp_path):
    c = HarborMergeClient(p3.MERGE, via="sudo")
    assert c.prefix == ["/usr/bin/sudo", "-n", "-H", "-u", "harbor"]
    with pytest.raises(ValueError):
        HarborMergeClient(p3.MERGE, via="ssh")  # no key
    with pytest.raises(ValueError):
        HarborMergeClient(p3.MERGE, via="ssh", ssh_key=tmp_path / "k", ssh_target="-oProxyCommand=x")
    with pytest.raises(ValueError):
        HarborMergeClient(p3.MERGE, via="telnet")
    cfg = CoordinatorConfig.from_env({"HARBOR_HOME": str(tmp_path)})
    assert cfg.harbor_merge_via == "ssh"
    c = HarborMergeClient.from_config(cfg)
    assert str(tmp_path / "config" / "coordinator-merge") in c.prefix
    assert f"UserKnownHostsFile={tmp_path / 'config' / 'known_hosts'}" in c.prefix


def run_door(world, command):
    env = world.gw.env()
    env["SSH_ORIGINAL_COMMAND"] = command
    return subprocess.run([PY, str(GATEWAY / "harbor-shell"), "coordinator-merge"], env=env,
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("command", [
    "",
    "git-upload-pack 'agent-harbor-sandbox'",
    "bash -c id",
    "harbor-merge",
    "harbor-merge shell",
    "harbor-merge record-test agent-harbor-sandbox task/1-x " + "a" * 40
    + " pass cmd --output-file /Users/harbor/agent-system/config/secrets.env",
    "harbor-merge agent-harbor-sandbox task/1-x HEAD",
    "/Users/harbor/bin/harbor-merge evaluate a b c",
])
def test_door_refuses_everything_but_harbor_merge(ssh_world, command):
    r = run_door(ssh_world, command)
    assert r.returncode == 1 and "denied" in r.stderr
    row = ssh_world.gw.audit()[-1]
    assert row[0] == "coordinator-merge" and row[3] == "denied"


def test_door_does_not_let_workers_in_and_coordinator_identity_still_refused(ssh_world):
    env = ssh_world.gw.env()
    env["SSH_ORIGINAL_COMMAND"] = "harbor-merge action-hash agent-harbor-sandbox task/1-x " + "a" * 40
    r = subprocess.run([PY, str(GATEWAY / "harbor-shell"), "mini-worker"], env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "command not allowed" in r.stderr
    r = subprocess.run([PY, str(GATEWAY / "harbor-shell"), "coordinator"], env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "coordinator identity" in r.stderr
    r = run_door(ssh_world, env["SSH_ORIGINAL_COMMAND"])
    assert r.returncode == 0 and len(r.stdout.strip()) == 64
    assert "HARBOR_VIA_SSH" not in os.environ


def test_merge_still_refused_without_evidence_through_the_door(ssh_world):
    with pytest.raises(MergeDenied, match="no open change_request"):
        ssh_world.merge.merge(p3.REPO, "task/99-x", "a" * 40)


def test_unreachable_door_is_unavailable_not_a_denial(tmp_path, monkeypatch):
    """Before the gateway step (or with sshd down) nothing is decided: retry later."""
    from agent_harbor.merge_gate import MergeUnavailable

    fake = tmp_path / "ssh"
    fake.write_text("#!/bin/sh\necho 'harbor@127.0.0.1: Permission denied (publickey).' >&2\nexit 255\n")
    fake.chmod(0o755)
    monkeypatch.setattr(merge_gate, "SSH", str(fake))
    c = HarborMergeClient(p3.MERGE, via="ssh", ssh_key=tmp_path / "k")
    with pytest.raises(MergeUnavailable, match="door unreachable"):
        c.project_docs("agent-harbor")


SHA40 = "a" * 40
_RT = "harbor-merge record-test agent-harbor-sandbox task/1-x " + SHA40 + " pass cmd "


@pytest.mark.parametrize("command", [
    _RT + "--output-file /dev/zero",
    _RT + "--output-f /dev/zero",          # argparse abbreviation of --output-file
    _RT + "--output-fi /Volumes/HomeData/x",
    _RT + "--output /dev/zero",
    _RT + "--output-file=/dev/zero",
    _RT + "--agent=x",                      # only the separated form is allowed
    _RT + "--ag x",                         # abbreviation of an allowed flag
    _RT + "--findings x",                   # flag of another subcommand
    _RT + "--agent --output-file",          # option-looking value
    _RT + "-- --output-file /dev/zero",
    _RT + "--agent",                        # missing value
    "harbor-merge evaluate agent-harbor-sandbox task/1-x " + SHA40 + " --deny",
    "harbor-merge agent-harbor-sandbox task/1-x " + SHA40 + " -h",
])
def test_door_option_allowlist_refuses(ssh_world, command):
    r = run_door(ssh_world, command)
    assert r.returncode == 1 and "denied" in r.stderr, r.stderr
    assert ssh_world.gw.audit()[-1][3] == "denied"


def test_parse_merge_allows_exactly_the_client_flags():
    """Every flag HarborMergeClient sends passes the door's allowlist."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("harbor_shell_mod", str(GATEWAY / "harbor-shell"))
    spec = importlib.util.spec_from_loader("harbor_shell_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    base = "agent-harbor-sandbox task/1-x " + SHA40
    for cmd in (
        "harbor-merge open-change agent-harbor-sandbox task/1-x --task-id 1 --author a",
        f"harbor-merge record-test {base} pass 'uv run pytest -q' --agent r --passed-count 3"
        f" --failed-count 0 --skipped-count 1 --output-hash {'b' * 64}",
        f"harbor-merge record-review {base} approve --reviewer r --findings '- one finding'",
        f"harbor-merge record-approval {base} owner --ttl-seconds 60 --deny",
        f"harbor-merge evaluate {base}",
        f"harbor-merge action-hash {base}",
        "harbor-merge project-docs agent-harbor-sandbox",
        f"harbor-merge {base}",
    ):
        assert mod.parse_merge(cmd)
    with pytest.raises(ValueError):
        mod.parse_merge(f"harbor-merge record-test {base} pass c --output-f /dev/zero")
