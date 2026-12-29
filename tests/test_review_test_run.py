"""The review worker's own test run: the two-step split (`uv sync --frozen`, then the test command
offline with UV_OFFLINE=1) in a throwaway HOME and per-task TMPDIR, the open-files limit, and the
pytest summary parser. (The deny-default Seatbelt profile and its live probe were removed with the
sandbox on 2026-10-26.)"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_harbor.worker import runner_dev, runner_review
from agent_harbor.worker.settings import WorkerConfig

PROJECT = "review-sb"


@pytest.fixture
def env(tmp_path):
    cfg = WorkerConfig(dev_root=tmp_path / "ws", git_config_path=tmp_path / "worker.gitconfig")
    cfg.git_config_path.write_text("[user]\n\tname = r\n\temail = r@invalid\n")
    proj = cfg.dev_root / PROJECT
    wt = proj / "worktrees" / "review-0003"
    wt.mkdir(parents=True)
    tmp = runner_dev.prepare_task_tmp(cfg, PROJECT, 3)
    return dict(cfg=cfg, wt=wt, tmp=tmp, root=tmp_path)


# ---- the two-step split ----------------------------------------------------------------------


def _record(monkeypatch, codes):
    calls = []

    def fake(cfg, argv, wt, e):
        calls.append({"argv": argv, "env": e, "cwd": wt})
        return codes[len(calls) - 1], f"out{len(calls)}"

    monkeypatch.setattr(runner_review, "_run_step", fake)
    return calls


def _run(env, cmd="uv run pytest -q"):
    return runner_review.measured_test_run(env["cfg"], cmd, env["wt"], env["tmp"], lambda: True)


def test_split_installs_locked_deps_then_tests_offline(env, monkeypatch):
    (env["wt"] / "uv.lock").write_text("version = 1\n")
    calls = _record(monkeypatch, [0, 0])
    assert _run(env) == (0, "out2")
    deps, tests = calls
    assert deps["argv"] == ["uv", "sync", "--frozen"]
    assert "UV_OFFLINE" not in deps["env"]
    assert tests["argv"] == ["uv", "run", "pytest", "-q"]
    assert tests["env"]["UV_OFFLINE"] == "1"
    for c in (deps, tests):
        e = c["env"]
        assert e["HOME"] == str(env["tmp"] / "home") and e["HOME"] != str(Path.home())
        assert e["TMPDIR"] == str(env["tmp"]) and e["UV_CACHE_DIR"] == str(env["tmp"] / "uv-cache")
        assert e["UV_PYTHON_INSTALL_DIR"] == str(Path.home() / ".local" / "share" / "uv" / "python")
        assert e["TMPPREFIX"].startswith(str(env["tmp"]))
        assert not any(k.startswith("HARBOR_") or "TOKEN" in k for k in e), sorted(e)
        assert c["cwd"] == env["wt"]


def test_split_without_lockfile_runs_only_the_offline_tests(env, monkeypatch):
    calls = _record(monkeypatch, [0])
    assert _run(env, "/bin/sh run-tests.sh") == (0, "out1")
    assert [c["argv"] for c in calls] == [["/bin/sh", "run-tests.sh"]]


def test_split_symlinked_lockfile_is_not_installed(env, monkeypatch):
    (env["root"] / "elsewhere.lock").write_text("x")
    (env["wt"] / "uv.lock").symlink_to(env["root"] / "elsewhere.lock")
    calls = _record(monkeypatch, [0])
    _run(env)
    assert len(calls) == 1 and calls[0]["argv"][:2] == ["uv", "run"]


def test_split_failed_install_is_a_failed_run_and_tests_never_start(env, monkeypatch):
    (env["wt"] / "uv.lock").write_text("version = 1\n")
    calls = _record(monkeypatch, [2, 0])
    code, out = _run(env)
    assert code == 2 and len(calls) == 1
    assert out.startswith("dependency install `uv sync --frozen` failed (exit 2); tests not run")


def test_split_lease_lost_after_install(env, monkeypatch):
    (env["wt"] / "uv.lock").write_text("version = 1\n")
    calls = _record(monkeypatch, [0, 0])
    r = runner_review.measured_test_run(env["cfg"], "uv run pytest", env["wt"], env["tmp"], lambda: False)
    assert r is None and len(calls) == 1


_NOFILE_CHILD = """
import json, resource, sys
from pathlib import Path
from agent_harbor.worker import runner_review
from agent_harbor.worker.settings import WorkerConfig

a = json.loads(sys.argv[1])
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))  # launchd's default soft limit
assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == 256
cfg = WorkerConfig(dev_root=Path(a["dev_root"]), git_config_path=Path(a["gitcfg"]))
code, out = runner_review.run_tests(cfg, "/bin/sh t.sh", Path(a["wt"]), lambda: True, Path(a["tmp"]))
print(json.dumps({"code": code, "out": out, "hard": None if hard == resource.RLIM_INFINITY else hard}))
"""


def test_open_files_soft_limit_is_raised_for_the_test_run(env):
    """launchd's default soft limit (256) makes real suites fail with EMFILE (seen on the mini).
    The low limit is applied only in a helper process (never to pytest itself, which may already
    hold more than 256 descriptors late in a full run); that process then calls run_tests."""
    import json
    import sys

    (env["wt"] / "t.sh").write_text("ulimit -n\n")
    args = dict(
        dev_root=str(env["cfg"].dev_root),
        gitcfg=str(env["cfg"].git_config_path),
        wt=str(env["wt"]),
        tmp=str(env["tmp"]),
    )
    proc = subprocess.run(
        [sys.executable, "-c", _NOFILE_CHILD, json.dumps(args)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout.strip().splitlines()[-1])
    target = runner_review.NOFILE_TARGET
    want = target if res["hard"] is None else min(target, res["hard"])
    assert res["code"] == 0 and int(res["out"].split()[0]) >= min(want, 8192), res


@pytest.mark.parametrize(
    "out, want",
    [
        ("....\n371 passed, 2 deselected, 1 warning in 292.79s (0:04:52)\n", (371, 0, 0)),
        ("= 1 failed, 370 passed, 31 skipped, 2 deselected, 1 warning in 284.10s =", (370, 1, 31)),
        ("3 passed, 1 skipped in 0.01s\ntrailing noise", (3, 0, 1)),
        ("2 errors in 0.30s", (0, 2, 0)),
    ],
)
def test_pytest_summary_counts_are_parsed(out, want):
    c = runner_review.parse_test_counts(out)
    assert (c["passed"], c["failed"], c["skipped"]) == want


@pytest.mark.parametrize("out", ["ok", "1 failed", "", "no tests ran in 0.01s", "passed in 1s"])
def test_unparseable_summary_gives_no_counts(out):
    assert runner_review.parse_test_counts(out) is None
