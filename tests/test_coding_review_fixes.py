"""Review fixes on task 0024 (2026-10-27): B3 agent-harbor always high risk, S1 owner override
never over a negative review/test, S2 the author cannot claim its review branch, S3 LAN-first
gateway host, M1 no duplicate owner approval on retry, M2 approvals never from a worker identity,
M3 waiting notice says when review is simply off, deploy ordering (coding off while
`sudo -n -u harbor` works)."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
import test_phase3_review_merge as p3
from conftest import Harbor, git
from phase1_helpers import MACBOOK_TOKEN, MINI_TOKEN
from test_coding_cross_review import buttons, confirm_row, to_waiting, waiting_notice
from test_harbor_merge import (  # noqa: F401  (setup: fixture)
    APPROVER,
    AUTHOR,
    BRANCH,
    REVIEWER,
    evidence,
    hm,
    merge,
    ok,
    publish_review,
    setup,
    write,
)

from agent_harbor.coordinator.review import override_data
from agent_harbor.merge_gate import MergeUnavailable
from agent_harbor.worker import coding_gate, runner_dev
from agent_harbor.worker.runner_dev import DevError
from agent_harbor.worker.settings import WorkerConfig

ROOT = Path(__file__).resolve().parents[1]
REPO, world = p3.REPO, p3.world  # noqa: F811  (fixture re-export)


# ---- B3: every change to the agent-harbor repo is high risk ---------------------------------------


@pytest.fixture
def ah(tmp_path):
    """An authoritative repo named agent-harbor with a low-risk-by-path change, reviewed and tested."""
    h = Harbor(tmp_path, repo="agent-harbor")
    assert h.push("main", agent="coordinator").returncode == 0
    git("checkout", "-q", "-b", "feature", "main", cwd=h.work)
    sha = write(h, "docs/notes.md")
    assert h.push("HEAD:%s" % BRANCH, agent=AUTHOR, via_ssh=True).returncode == 0
    ok(hm(h, "open-change", "agent-harbor", BRANCH))
    assert publish_review(h, sha).returncode == 0
    ok(hm(h, "record-review", "agent-harbor", BRANCH, sha, "approve"))
    ok(hm(h, "record-test", "agent-harbor", BRANCH, sha, "pass", "uv run pytest -q"))
    return h, sha


def test_agent_harbor_repo_every_change_needs_owner(ah):
    h, sha = ah
    ev = ok(hm(h, "evaluate", "agent-harbor", BRANCH, sha))
    assert ev["risk"] == "high" and ev["risk_reasons"][0] == "repo agent-harbor (every change is high risk)"
    r = hm(h, "agent-harbor", BRANCH, sha)
    assert r.returncode == 1 and "high risk (repo agent-harbor" in r.stderr
    ok(hm(h, "record-approval", "agent-harbor", BRANCH, sha, APPROVER))
    assert ok(hm(h, "agent-harbor", BRANCH, sha))["risk"] == "high"


def test_other_repos_keep_path_based_risk(harbor, setup):  # noqa: F811
    evidence(harbor, setup)  # src/app.py in "sandbox": low
    assert ok(merge(harbor, setup))["risk"] == "low"


# ---- S1: an owner override never overrides a review or test that happened ----------------------


def _force_owner_row(harbor, sha):
    """An owner_approval that got in anyway (e.g. recorded before the review arrived)."""
    con = sqlite3.connect(str(harbor.data / "agent.sqlite"))
    con.execute(
        "INSERT INTO owner_approval (change_id, sha, action_hash, decided_by, reason, created_at, expires_at)"
        " VALUES (1, ?, ?, ?, 'owner override', '2026-01-01T00:00:00Z', '2999-01-01T00:00:00Z')",
        (sha, hm(harbor, "action-hash", "sandbox", BRANCH, sha).stdout.strip(), APPROVER),
    )
    con.commit()
    con.close()


@pytest.mark.parametrize(
    "verdict,result,needle",
    [
        ("request_changes", "pass", "request_changes"),
        ("approve", "fail", "failed"),
    ],
)
def test_owner_override_refused_after_negative_review_or_test(harbor, setup, verdict, result, needle):  # noqa: F811
    sha = setup
    evidence(harbor, sha, verdict=verdict, result=result)
    r = hm(harbor, "record-owner-approval", "sandbox", BRANCH, sha, APPROVER)
    assert r.returncode == 1 and "owner override refused" in r.stderr
    r = hm(harbor, "evaluate", "sandbox", BRANCH, sha, "--no-review")
    assert r.returncode == 1 and "owner override refused" in r.stderr
    _force_owner_row(harbor, sha)
    r = merge(harbor, sha)
    assert r.returncode == 1 and needle in r.stderr  # the agent evidence decides
    con = sqlite3.connect(str(harbor.data / "agent.sqlite"))
    assert con.execute("SELECT COUNT(*) FROM merge_record").fetchone() == (0,)
    con.close()


def test_owner_override_refused_when_only_a_test_run_exists(harbor, setup):  # noqa: F811
    sha = setup
    assert publish_review(harbor, sha).returncode == 0
    ok(hm(harbor, "record-test", "sandbox", BRANCH, sha, "fail", "pytest"))
    r = hm(harbor, "record-owner-approval", "sandbox", BRANCH, sha, APPROVER)
    assert r.returncode == 1 and "already tested" in r.stderr


def test_owner_override_still_works_without_any_review(harbor, setup):  # noqa: F811
    sha = setup
    first = ok(hm(harbor, "record-owner-approval", "sandbox", BRANCH, sha, APPROVER))
    # M1: a retry reuses the unconsumed row instead of adding a second one
    again = ok(hm(harbor, "record-owner-approval", "sandbox", BRANCH, sha, APPROVER))
    assert again["owner_approval_id"] == first["owner_approval_id"] and again["reused"] is True
    out = ok(merge(harbor, sha))
    assert out["evidence"] == "owner_override"
    con = sqlite3.connect(str(harbor.data / "agent.sqlite"))
    assert con.execute("SELECT COUNT(*) FROM owner_approval").fetchone() == (1,)
    con.close()


# ---- M2: approvals are never recorded from a worker identity -------------------------------------


@pytest.mark.parametrize("extra", [{"HARBOR_AGENT": "mini-worker"}, {"HARBOR_VIA_SSH": "1"}])
@pytest.mark.parametrize("sub", ["record-approval", "record-owner-approval"])
def test_approvals_refused_from_worker_context(harbor, setup, extra, sub):  # noqa: F811
    r = hm(harbor, sub, "sandbox", BRANCH, setup, APPROVER, **extra)
    assert r.returncode == 1 and "cannot be recorded from a worker identity" in r.stderr
    # the coordinator's own context still works
    ok(hm(harbor, sub, "sandbox", BRANCH, setup, APPROVER, HARBOR_AGENT="coordinator"))


# ---- S2: the author cannot create (and so block) its own review branch ---------------------------


def test_author_cannot_create_its_review_branch_reviewer_can(harbor, setup):  # noqa: F811
    r = publish_review(harbor, setup, agent=AUTHOR)
    assert r.returncode != 0 and "author cannot create its review branch" in r.stderr
    assert publish_review(harbor, setup, agent=REVIEWER).returncode == 0
    assert ("sandbox", "refs/heads/review/7-feature", REVIEWER) in harbor.owners()
    # a review branch with no task branch behind it is unaffected (no author known)
    assert harbor.push("main:review/99-x", agent=AUTHOR, via_ssh=True).returncode == 0


# ---- M1 in the coordinator: a retried merge does not record a second owner approval -----------


async def test_retried_owner_override_merge_records_one_owner_approval(world, monkeypatch):
    _author, tr = to_waiting(world)
    assert await world.press(override_data(tr["track_id"], tr["head_sha"])) == "processed"
    yes, *_ = buttons(confirm_row(world))  # 0143d: [Details] too
    real = world.merge.merge
    calls = []

    def flaky(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise MergeUnavailable("ssh to the merge door timed out")
        return real(*a, **k)

    monkeypatch.setattr(world.merge, "merge", flaky)
    records = []
    real_rec = world.merge.record_owner_approval
    monkeypatch.setattr(
        world.merge, "record_owner_approval", lambda *a, **k: records.append(a) or real_rec(*a, **k)
    )
    assert await world.press(yes["callback_data"]) == "processed"
    # the confirm ran one round: owner approval recorded, then the merge call failed (transient)
    assert world.track()["state"] == "approved" and len(calls) == 1
    world.h.service.advance_pipeline()  # retried: reuses the recorded owner approval
    assert world.main() == tr["head_sha"] and world.track()["state"] == "merged"
    assert world.evidence("SELECT COUNT(*), MIN(consumed_at IS NOT NULL) FROM owner_approval") == [(1, 1)]
    assert len(calls) == 2 and len(records) == 1  # the retry did not record again


# ---- M3: "online but review not enabled" is not "asleep" ------------------------------------------


def test_waiting_notice_when_reviewer_online_without_review(world):
    world.worker(MINI_TOKEN, review=False)  # Shelly heartbeats but does not review
    to_waiting(world)
    row = waiting_notice(world)
    assert "(Mac mini is online, but review is not enabled there)" in row["text"]
    assert "asleep" not in row["text"]


# ---- S3: LAN first, Tailscale fallback for the gateway --------------------------------------------


def test_gateway_host_list_from_env():
    cfg = WorkerConfig.from_env(
        {"HARBOR_GATEWAY_HOST": "harbor@mac-mini.local, harbor@100.64.0.10"}
    )
    assert cfg.gateway_host == "harbor@mac-mini.local"
    assert cfg.gateway_candidates() == ("harbor@mac-mini.local", "harbor@100.64.0.10")
    assert WorkerConfig.from_env({"HARBOR_GATEWAY_HOST": "harbor@localhost"}).gateway_candidates() == (
        "harbor@localhost",
    )
    for bad in ("harbor@a,,harbor@b", "harbor@a,-oProxyCommand=x", "harbor@a,harbor@a", "harbor@a:repo"):
        with pytest.raises(ValueError):
            WorkerConfig.from_env({"HARBOR_GATEWAY_HOST": bad})


def test_single_gateway_host_is_never_probed(monkeypatch, tmp_path):
    monkeypatch.setattr(runner_dev, "_git", lambda *a, **k: pytest.fail("probed"))
    cfg = WorkerConfig(gateway_host="harbor@localhost")
    assert (
        runner_dev.select_gateway_host(cfg, "x", {"GIT_SSH_COMMAND": "ssh"}, tmp_path) == "harbor@localhost"
    )


def test_gateway_probe_order_and_timeout(monkeypatch, tmp_path):
    seen = []

    def fake(args, cwd, env, timeout=300):
        seen.append((args[2], env["GIT_SSH_COMMAND"]))
        if "lan" in args[2]:
            raise DevError(
                "git ls-remote failed (exit 128): ssh: connect to host lan port 22: Operation timed out"
            )
        return ""

    monkeypatch.setattr(runner_dev, "_git", fake)
    cfg = WorkerConfig(gateway_host="harbor@lan", gateway_hosts=("harbor@lan", "harbor@ts"))
    assert (
        runner_dev.select_gateway_host(cfg, "proj", {"GIT_SSH_COMMAND": "ssh -i k"}, tmp_path) == "harbor@ts"
    )
    assert seen == [("harbor@lan:proj", "ssh -i k -o ConnectTimeout=5")] * 1 + [
        ("harbor@ts:proj", "ssh -i k -o ConnectTimeout=5")
    ]
    monkeypatch.setattr(runner_dev, "_git", lambda *a, **k: (_ for _ in ()).throw(DevError("down")))
    with pytest.raises(DevError, match="no gateway host answered"):
        runner_dev.select_gateway_host(cfg, "proj", {"GIT_SSH_COMMAND": "ssh"}, tmp_path)


def test_dev_task_falls_back_then_returns_to_the_lan(world):
    """End to end on the fake gateway: the LAN name is down for the first task (Tailscale used),
    up for the second (origin switches back to the LAN host; pushes still land)."""
    down = world.tmp / "lan-down"
    down.touch()
    wrapper = world.tmp / "ssh-lan-wrapper"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *mini-lan*) [ -e "{down}" ] && {{ echo "ssh: connect to host mini-lan port 22:'
        ' Operation timed out" >&2; exit 255; };; esac\n'
        f'exec "{world.ssh}" "$@"\n'
    )
    wrapper.chmod(0o700)
    author = world.worker(MACBOOK_TOKEN)
    key = world.keys["macbook-worker"]
    author.cfg = WorkerConfig(
        **{
            **{f: getattr(author.cfg, f) for f in author.cfg.__dataclass_fields__},
            "gateway_host": "harbor@mini-lan",
            "gateway_hosts": ("harbor@mini-lan", "harbor@mini-ts"),
            "git_ssh_command": f"{wrapper} -i {key} -o IdentitiesOnly=yes -o BatchMode=yes",
        }
    )
    repo = author.cfg.dev_root / REPO / "repo.git"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}

    def origin():
        return git("--git-dir", str(repo), "config", "--get", "remote.origin.url", env=env).stdout.strip()

    world.dev("please edit docs/notes.md")
    assert author.run_once()["status"] == "completed", world.h.db.task(1)["error"]
    assert origin() == f"harbor@mini-ts:{REPO}"
    down.unlink()
    world.dev("please edit docs/other.md")
    assert author.run_once()["status"] == "completed", world.h.db.task(2)["error"]
    assert origin() == f"harbor@mini-lan:{REPO}"
    assert world.tip(f"refs/heads/{world.h.db.task(2)['branch']}") == world.h.db.task(2)["commit_sha"]


# ---- deploy ordering: no coding while `sudo -n -u harbor` works -----------------------------------


def test_worker_forces_coding_off_while_harbor_sudo_works():
    cfg = WorkerConfig(dev_enabled=True, review_enabled=True)
    off = coding_gate.apply(cfg, check=lambda: True)
    assert (off.dev_enabled, off.review_enabled, off.harbor_sudo_open) == (False, False, True)
    on = coding_gate.apply(cfg, check=lambda: False)
    assert (on.dev_enabled, on.review_enabled, on.harbor_sudo_open) == (True, True, False)
    idle = WorkerConfig()
    assert coding_gate.apply(idle, check=lambda: pytest.fail("checked")) is idle


def test_sudo_check_command(monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 1)

    assert coding_gate.harbor_sudo_open(run) is False
    assert seen == [["/usr/bin/sudo", "-n", "-u", "harbor", "/usr/bin/true"]]


def test_status_full_shows_the_coding_gate(world):
    import dataclasses

    shelly = world.worker(MINI_TOKEN)
    shelly.cfg = dataclasses.replace(
        shelly.cfg, dev_enabled=False, review_enabled=False, harbor_sudo_open=True
    )
    shelly.register()
    inky = world.worker(MACBOOK_TOKEN)
    inky.cfg = dataclasses.replace(inky.cfg, harbor_sudo_open=False)
    inky.register()
    text = world.h.service.status_text()
    assert "Coding gate 🐢 Shelly" in text and "WORKS" in text and "agent-harbor-temp" in text
    assert "`sudo -n -u harbor` refused (checked at start)" in text
    assert "harbor_sudo" not in text  # not listed as a capability


def _lib(func, *args, env):
    e = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"], **env}
    return subprocess.run(
        [
            "/bin/zsh",
            "-c",
            f'AH_INSTALL_LIB_ONLY=1 source "$0"; {func} "$@"',
            str(ROOT / "scripts/install-mini.sh"),
            *args,
        ],
        capture_output=True,
        text=True,
        env=e,
        timeout=60,
    )


@pytest.fixture
def fake_sudo(tmp_path):
    def make(rc: int) -> dict:
        p = tmp_path / f"sudo{rc}"
        p.write_text(f'#!/bin/sh\necho "$*" >> {tmp_path}/sudo.log\nexit {rc}\n')
        p.chmod(0o700)
        return {"AH_SUDO": str(p)}

    return make


def test_installer_refuses_enable_dev_while_harbor_sudo_works(tmp_path, fake_sudo):
    marker = tmp_path / "coding-enabled"
    r = _lib("enable_dev", str(marker), env=fake_sudo(0))
    assert (
        r.returncode == 1 and "sudo -n -u harbor still works" in r.stdout and "agent-harbor-temp" in r.stdout
    )
    assert not marker.exists()
    assert (tmp_path / "sudo.log").read_text().split() == ["-n", "-u", "harbor", "/usr/bin/true"]
    r = _lib("enable_dev", str(marker), env=fake_sudo(1))
    assert r.returncode == 0, r.stdout + r.stderr
    assert marker.exists() and marker.stat().st_mode & 0o077 == 0


@pytest.mark.skipif(not Path("/usr/bin/plutil").exists(), reason="macOS plutil")
def test_installer_writes_the_coding_switch_into_the_worker_plist(tmp_path, fake_sudo):
    plist = tmp_path / "w.plist"
    marker = tmp_path / "coding-enabled"

    def env_of():
        shutil.copy(ROOT / "launchd/mini/com.agentharbor.worker.plist", plist)
        return plist

    def flags():
        e = plistlib.loads(plist.read_bytes())["EnvironmentVariables"]
        return e["HARBOR_DEV_ENABLED"], e["HARBOR_REVIEW_ENABLED"]

    r = _lib("apply_coding", str(env_of()), str(marker), env=fake_sudo(1))
    assert r.returncode == 0 and flags() == ("0", "0") and "coding OFF" in r.stdout
    marker.write_text("enabled\n")
    r = _lib("apply_coding", str(env_of()), str(marker), env=fake_sudo(1))
    assert r.returncode == 0 and flags() == ("1", "1") and "coding ON" in r.stdout
    # the rule came back: kept off, loudly, the install goes on
    r = _lib("apply_coding", str(env_of()), str(marker), env=fake_sudo(0))
    assert r.returncode == 0 and flags() == ("0", "0") and "WARNING kept off" in r.stdout


def test_installer_shape_for_the_coding_switch():
    s = (ROOT / "scripts/install-mini.sh").read_text()
    assert "--enable-dev) DEV=on" in s and "--disable-dev) DEV=off" in s
    assert "out=$(apply_coding $plist $CODING $CODING_ACCEPT)" in s  # task 0034: + the accept file
    # the switch is applied after the copy and before the lint + relaunch
    assert s.index("apply_coding $plist") < s.index("plutil -lint $plist") < s.index("relaunch $label $plist")
    assert json.loads((ROOT / "gateway/risk-policy.json").read_text())["always_high_repos"] == [
        "agent-harbor"
    ]
