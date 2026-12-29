"""Dev task git safety (review of 4714ce3): the worker's checks on the worktree's `.git` / gitdir and
on repo-local git config before its own commit/push, and hooks never running in the worker's git.
(The OS sandbox for the model, its tests and its live probe were removed on 2026-10-26.)"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN
from test_phase2_dev import REPO, DevWorld

from agent_harbor.worker import runner_dev
from agent_harbor.worker.settings import WorkerConfig

ROOT = Path(__file__).resolve().parent.parent


def clean_env(tmp: Path) -> dict[str, str]:
    """Git with no personal or system config."""
    (tmp / "empty.gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.invalid\n")
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp),
        "GIT_CONFIG_GLOBAL": str(tmp / "empty.gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def g(*args, cwd, env):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)


@pytest.fixture
def layout(tmp_path):
    """<root>/repo.git (bare clone) + <root>/worktrees/task-0001, as prepare_worktree builds it."""
    env = clean_env(tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    g("init", "-q", "-b", "main", cwd=src, env=env)
    (src / "a.txt").write_text("a\n")
    g("add", "a.txt", cwd=src, env=env)
    g("commit", "-q", "-m", "init", cwd=src, env=env)
    root = tmp_path / "proj"
    root.mkdir()
    repo = root / "repo.git"
    g("clone", "-q", "--bare", str(src), str(repo), cwd=root, env=env)
    wt = root / "worktrees" / "task-0001"
    g("worktree", "add", "-q", "-b", "task/0001-x", str(wt), "main", cwd=repo, env=env)
    return repo, wt, env


# ---- model env ----------------------------------------------------------------------------------


def test_model_env_uses_the_task_tmpdir_and_no_remote(tmp_path, monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hooksPath'='/x'")
    monkeypatch.setenv("HARBOR_WORKER_TOKEN_X", "secret-looking")
    cfg = WorkerConfig(dev_root=tmp_path)
    env = runner_dev.model_env(cfg, tmp_path / "t")
    assert env["TMPDIR"] == str(tmp_path / "t") and env["UV_CACHE_DIR"] == str(tmp_path / "t" / "uv-cache")
    assert env["GIT_CONFIG_GLOBAL"] == str(tmp_path / "t" / "gitconfig")
    assert env["GIT_SSH_COMMAND"] == "/usr/bin/false"
    for k in ("SSH_AUTH_SOCK", "GIT_CONFIG_PARAMETERS", "HARBOR_WORKER_TOKEN_X"):
        assert k not in env


# ---- repo-local git config ----------------------------------------------------------------------


def test_forbidden_config_keys():
    names = [
        "core.repositoryformatversion",
        "core.bare",
        "remote.origin.url",
        "remote.origin.fetch",
        "branch.task/0001-x.remote",
        "core.hookspath",
        "core.sshcommand",
        "core.fsmonitor",
        "alias.st",
        "include.path",
        "includeif.gitdir:/x.path",
        "filter.evil.clean",
        "diff.evil.textconv",
        "credential.helper",
        "credential.https://x.helper",
        "url.file:///x/.insteadof",
        "remote.origin.uploadpack",
    ]
    bad = runner_dev.forbidden_config_keys(names)
    assert bad == names[5:]
    assert runner_dev.forbidden_config_keys(["Core.HooksPath", "ALIAS.x"]) == ["Core.HooksPath", "ALIAS.x"]


def test_clean_clone_config_passes(layout):
    repo, wt, _ = layout
    runner_dev.check_repo_config(repo, wt)
    runner_dev.verify_git_layout(repo, wt)


@pytest.mark.parametrize(
    "key,value",
    [
        ("core.hooksPath", "/tmp/evil-hooks"),
        ("core.sshCommand", "sh -c 'id'"),
        ("core.fsmonitor", "/tmp/evil"),
        ("alias.st", "!sh -c id"),
        ("include.path", "/tmp/evil.gitconfig"),
        ("includeIf.gitdir:/.path", "/tmp/evil.gitconfig"),
        ("filter.lfs.clean", "sh -c id"),
        ("diff.x.textconv", "sh -c id"),
        ("credential.helper", "store"),
        ("url.file:///tmp/evil/.insteadOf", "harbor@mini:"),
    ],
)
def test_dangerous_repo_config_is_refused(layout, key, value):
    repo, wt, env = layout
    g("config", key, value, cwd=wt, env=env)  # what `git -C . config ...` in the worktree writes
    with pytest.raises(runner_dev.DevError, match="refusing to run git"):
        runner_dev.check_repo_config(repo, wt)


def test_per_worktree_config_is_checked_too(layout):
    repo, wt, _ = layout
    (repo / "worktrees" / wt.name / "config.worktree").write_text("[core]\n\thooksPath = /tmp/x\n")
    with pytest.raises(runner_dev.DevError, match="hookspath"):
        runner_dev.check_repo_config(repo, wt)


def test_unparsable_or_symlinked_config_is_refused(layout, tmp_path):
    repo, wt, _ = layout
    (repo / "worktrees" / wt.name / "config.worktree").write_text("[core\n")
    with pytest.raises(runner_dev.DevError, match="cannot parse"):
        runner_dev.check_repo_config(repo, wt)
    (repo / "worktrees" / wt.name / "config.worktree").unlink()
    (tmp_path / "other.config").write_text("[user]\n\tname = x\n")
    (repo / "worktrees" / wt.name / "config.worktree").symlink_to(tmp_path / "other.config")
    with pytest.raises(runner_dev.DevError, match="symlink"):
        runner_dev.check_repo_config(repo, wt)


# ---- .git file and gitdir -----------------------------------------------------------------------


@pytest.mark.parametrize("target", [".git", "gitdir", "commondir"])
def test_repointed_worktree_is_refused(layout, tmp_path, target):
    repo, wt, _ = layout
    gitdir = repo / "worktrees" / wt.name
    path = {".git": wt / ".git", "gitdir": gitdir / "gitdir", "commondir": gitdir / "commondir"}[target]
    evil = {".git": f"gitdir: {tmp_path}/evil\n", "gitdir": f"{tmp_path}/x/.git\n"}
    path.write_text(evil.get(target, "/tmp\n"))
    with pytest.raises(runner_dev.DevError, match="was changed"):
        runner_dev.verify_git_layout(repo, wt)


def test_git_file_replaced_by_symlink_or_directory_is_refused(layout, tmp_path):
    repo, wt, _ = layout
    content = (wt / ".git").read_text()
    (tmp_path / "fake.git").write_text(content)
    (wt / ".git").unlink()
    (wt / ".git").symlink_to(tmp_path / "fake.git")
    with pytest.raises(runner_dev.DevError, match="not a regular file"):
        runner_dev.verify_git_layout(repo, wt)
    (wt / ".git").unlink()
    (wt / ".git").mkdir()
    with pytest.raises(runner_dev.DevError, match="not a regular file"):
        runner_dev.verify_git_layout(repo, wt)


def test_worker_git_never_runs_hooks(layout, tmp_path):
    """Even with hooks in the repo's own hooks dir and in a configured hooksPath, the worker's
    commit runs none of them (-c core.hooksPath=/dev/null beats repo config)."""
    repo, wt, env = layout
    marker = tmp_path / "hook-ran"
    for hooks in (repo / "hooks", tmp_path / "evil-hooks"):
        hooks.mkdir(exist_ok=True)
        for name in ("pre-commit", "commit-msg", "post-commit"):
            h = hooks / name
            h.write_text(f"#!/bin/sh\necho {name} >> '{marker}'\n")
            h.chmod(0o755)
    g("config", "core.hooksPath", str(tmp_path / "evil-hooks"), cwd=wt, env=env)
    (wt / "b.txt").write_text("b\n")
    runner_dev._git(["add", "-A"], wt, env)
    runner_dev._git(["commit", "-q", "-m", "x"], wt, env)
    assert not marker.exists()
    # control: plain git (what the worker ran before this fix) does run them
    (wt / "c.txt").write_text("c\n")
    g("add", "-A", cwd=wt, env=env)
    g("commit", "-q", "-m", "y", cwd=wt, env=env)
    assert "pre-commit" in marker.read_text()


# ---- end to end through the worker --------------------------------------------------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = DevWorld(tmp_path, monkeypatch)
    w.marker = tmp_path / "planted-ran"
    monkeypatch.setenv("FAKE_CLAUDE_MARKER", str(w.marker))
    # stands in for ~/.ssh/authorized_keys or the journal: the worker must never write through to it
    w.victim = tmp_path / "victim.txt"
    w.victim.write_text("victim\n")
    w.victim.chmod(0o644)
    monkeypatch.setenv("FAKE_CLAUDE_VICTIM", str(w.victim))
    return w


def assert_victim_untouched(w):
    assert w.victim.read_text() == "victim\n"
    assert (w.victim.stat().st_mode & 0o777) == 0o644


@pytest.mark.parametrize(
    "kind,why", [("hook", "core.hookspath"), ("alias", "alias.st"), ("gitdir", "was changed")]
)
def test_planted_git_attacks_stop_the_worker_before_commit(world, kind, why):
    world.dev_task(f"please plant {kind}")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "failed"
    err = world.h.db.task(1)["error"]
    assert why in err and "nothing" in err
    assert not world.marker.exists()  # no hook or alias ran
    refs = subprocess.run(
        ["git", "--git-dir", str(world.gw.bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert refs == ["refs/heads/main"]  # nothing pushed
    names = [c["name"] for c in d.journal.checkpoints(1)]
    assert "committed" not in names and "pushed" not in names


def _pushed_refs(world):
    return subprocess.run(
        ["git", "--git-dir", str(world.gw.bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()


@pytest.mark.parametrize(
    "kind,why",
    [
        ("logsymlink", "is a symlink"),
        ("editmsg", "is a symlink"),
        ("hardlink", "is a hard link"),
        ("fifo", "not a regular file"),
        ("head", "moved off the task branch"),
        ("detach", "moved off the task branch"),
    ],
)
def test_planted_gitdir_links_and_moved_head_stop_the_worker(world, kind, why):
    world.dev_task(f"please plant {kind}")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "failed"
    err = world.h.db.task(1)["error"]
    assert why in err and "nothing" in err, err
    assert_victim_untouched(world)
    assert _pushed_refs(world) == ["refs/heads/main"]


def test_index_written_by_the_model_is_rebuilt_from_head(world):
    world.dev_task("please plant index")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "completed"
    sha = world.h.db.task(1)["commit_sha"]
    files = subprocess.run(
        ["git", "--git-dir", str(world.gw.bare), "ls-tree", "-r", "--name-only", sha],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert "planted.txt" in files and "evil-staged.txt" not in files


def test_retry_does_not_write_through_a_symlink_planted_in_the_task_tmpdir(world):
    world.dev_task("please plant tmplink")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "completed"
    gc = runner_dev.task_tmp_dir(d.cfg, REPO, 1) / "gitconfig"
    assert gc.is_symlink()  # the model left a link to the victim behind
    with world.h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=1")
    assert world.h.db.retry_task(1, actor=f"telegram:{AUTH}")[0]
    assert d.run_once()["status"] == "completed"  # the retry recreated the tmp dir
    assert_victim_untouched(world)
    assert gc.is_symlink()  # planted again by the retried (fake) model run
    runner_dev.prepare_task_tmp(d.cfg, REPO, 1)
    assert_victim_untouched(world)
    assert gc.is_file() and not gc.is_symlink() and (gc.stat().st_mode & 0o777) == 0o600


# ---- unit: model-writable paths are never followed ----------------------------------------------


def _tmp_cfg(tmp_path):
    cfg = WorkerConfig(dev_root=tmp_path / "ws", git_config_path=tmp_path / "worker.gitconfig")
    cfg.git_config_path.write_text("[user]\n\tname = macbook-worker\n")
    return cfg


def test_prepare_task_tmp_recreates_the_dir_without_following_links(tmp_path):
    cfg = _tmp_cfg(tmp_path)
    victim = tmp_path / "victim"
    victim.write_text("victim\n")
    victim.chmod(0o644)
    vdir = tmp_path / "victim-dir"
    vdir.mkdir()
    (vdir / "keep").write_text("keep\n")
    tmp = runner_dev.prepare_task_tmp(cfg, "proj", 1)
    assert (tmp / "gitconfig").read_text() == cfg.git_config_path.read_text()
    # what a model could leave behind for the next (unsandboxed) run
    (tmp / "gitconfig").unlink()
    (tmp / "gitconfig").symlink_to(victim)
    (tmp / "uv-cache" / "evil").symlink_to(vdir)
    os.link(victim, tmp / "hard")
    (tmp / "leftover").write_text("x")
    tmp = runner_dev.prepare_task_tmp(cfg, "proj", 1)
    assert victim.read_text() == "victim\n" and (victim.stat().st_mode & 0o777) == 0o644
    assert (vdir / "keep").exists()
    assert sorted(x.name for x in tmp.iterdir()) == ["gitconfig", "uv-cache"]
    assert list((tmp / "uv-cache").iterdir()) == []
    st = os.lstat(tmp / "gitconfig")
    assert not (tmp / "gitconfig").is_symlink() and (st.st_mode & 0o777) == 0o600
    # the task tmp directory itself replaced by a symlink to a victim directory
    runner_dev.remove_tree_nofollow(tmp)
    tmp.symlink_to(vdir)
    tmp = runner_dev.prepare_task_tmp(cfg, "proj", 1)
    assert not tmp.is_symlink() and (vdir / "keep").exists() and not (vdir / "gitconfig").exists()


def test_write_new_file_refuses_an_existing_symlink(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("v")
    (tmp_path / "f").symlink_to(victim)
    with pytest.raises(FileExistsError):
        runner_dev.write_new_file(tmp_path / "f", b"x")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    with pytest.raises(FileExistsError):
        runner_dev.write_new_file(tmp_path / "dangling", b"x")
    assert victim.read_text() == "v" and not (tmp_path / "nowhere").exists()


def test_secure_gitdir_passes_a_clean_gitdir_and_drops_reflogs(layout):
    repo, wt, _ = layout
    gitdir = runner_dev.expected_gitdir(repo, wt)
    assert (gitdir / "logs").exists()
    runner_dev.secure_gitdir(repo, wt)
    assert not (gitdir / "logs").exists()


@pytest.mark.parametrize("kind", ["symlink", "dirlink", "hardlink", "fifo"])
def test_secure_gitdir_refuses_links_and_special_files(layout, tmp_path, kind):
    repo, wt, _ = layout
    gitdir = runner_dev.expected_gitdir(repo, wt)
    victim = tmp_path / "victim"
    victim.write_text("v")
    if kind == "symlink":
        (gitdir / "logs" / "HEAD").unlink()
        (gitdir / "logs" / "HEAD").symlink_to(victim)
    elif kind == "dirlink":
        (gitdir / "refs").mkdir(exist_ok=True)
        (gitdir / "refs" / "bisect").symlink_to(tmp_path)
    elif kind == "hardlink":
        os.link(victim, gitdir / "COMMIT_EDITMSG")
    else:
        os.mkfifo(gitdir / "COMMIT_EDITMSG")
    with pytest.raises(runner_dev.DevError, match="symlink|hard link|not a regular file"):
        runner_dev.secure_gitdir(repo, wt)
    assert victim.read_text() == "v"


def test_verify_head(layout):
    repo, wt, env = layout
    base = g("rev-parse", "HEAD", cwd=wt, env=env).stdout.strip()
    runner_dev.verify_head(wt, env, "task/0001-x", base)
    gitdir = runner_dev.expected_gitdir(repo, wt)
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n")
    with pytest.raises(runner_dev.DevError, match="moved off"):
        runner_dev.verify_head(wt, env, "task/0001-x", base)
    (gitdir / "HEAD").write_text(base + "\n")
    with pytest.raises(runner_dev.DevError, match="moved off"):
        runner_dev.verify_head(wt, env, "task/0001-x", base)
    (gitdir / "HEAD").write_text("ref: refs/heads/task/0001-x\n")
    # a base the branch does not descend from
    other = wt.parent / "other"
    g("worktree", "add", "-q", "--orphan", "-b", "orphan", str(other), cwd=repo, env=env)
    (other / "o.txt").write_text("o\n")
    g("add", "o.txt", cwd=other, env=env)
    g("commit", "-q", "-m", "orphan", cwd=other, env=env)
    orphan = g("rev-parse", "HEAD", cwd=other, env=env).stdout.strip()
    with pytest.raises(runner_dev.DevError, match="descends"):
        runner_dev.verify_head(wt, env, "task/0001-x", orphan)


def test_reset_index_drops_what_the_model_staged(layout):
    repo, wt, env = layout
    blob = g("rev-parse", ":a.txt", cwd=wt, env=env).stdout.strip()
    g("update-index", "--add", "--cacheinfo", f"100644,{blob},evil.txt", cwd=wt, env=env)
    g("update-index", "--skip-worktree", "evil.txt", cwd=wt, env=env)
    runner_dev.reset_index(repo, wt, env)
    assert g("ls-files", cwd=wt, env=env).stdout.split() == ["a.txt"]
