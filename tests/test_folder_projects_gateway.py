"""Task 0039 folder projects, gateway side: `harbor-merge create-repo` and the door allowlist.

Real git, real hooks, real ACLs (macOS `chmod +a`) in temp dirs. The ACL reader is the current
user (on the mini it is miniowner; HARBOR_REPO_READER exists for tests only)."""

from __future__ import annotations

import getpass
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys

import pytest
from conftest import GATEWAY, PY, git

MERGE = GATEWAY / "harbor-merge"
SHELL = GATEWAY / "harbor-shell"
ME = getpass.getuser()
SHA40 = "a" * 40

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACLs (chmod +a)")


def hm(harbor, *args, **extra):
    env = harbor.env(**extra)
    env.setdefault("HARBOR_REPO_READER", ME)
    return subprocess.run([PY, str(MERGE), *args], env=env, capture_output=True, text=True, timeout=60)


def ok(r):
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def denied(r, text):
    assert r.returncode == 1, r.stdout
    assert text in r.stderr, r.stderr


def acl(path) -> str:
    return subprocess.run(["/bin/ls", "-led", str(path)], capture_output=True, text=True).stdout


# ---- create-repo -----------------------------------------------------------------------------


def test_create_repo_installs_the_same_hooks_and_permissions(harbor):
    out = ok(hm(harbor, "create-repo", "media-watch"))
    bare = harbor.repos / "media-watch.git"
    assert out["created"] is True and out["seeded"] is False and out["main"] is None
    assert out["path"] == str(bare) and out["reader"] == ME
    # hooks: symlinks to the installed hooks next to harbor-merge, like bootstrap-harbor.sh
    for h in ("update", "post-receive"):
        link = bare / "hooks" / h
        assert link.is_symlink() and os.readlink(link) == str(GATEWAY / "hooks" / h)
    cfg = git("--git-dir", str(bare), "config", "core.sharedRepository").stdout.strip()
    assert cfg == "0600"
    assert git("--git-dir", str(bare), "symbolic-ref", "HEAD").stdout.strip() == "refs/heads/main"
    assert (bare.stat().st_mode & 0o077) == 0
    assert f"user:{ME} allow list,search" in acl(bare)
    assert f"user:{ME} allow read" in acl(bare / "HEAD")
    assert not (bare / "harbor-mirror").exists()  # GitHub mirror is optional, set up by hand
    # nothing half-made left behind
    assert [p.name for p in harbor.repos.iterdir() if p.name.startswith(".")] == []
    # audited in harbor's agent.sqlite
    con = sqlite3.connect(str(harbor.data / "agent.sqlite"))
    row = con.execute("SELECT action, repo, decision FROM merge_audit ORDER BY id DESC").fetchone()
    con.close()
    assert row == ("create-repo", "media-watch", "allowed")


def test_create_repo_is_idempotent_and_keeps_contents(harbor):
    ok(hm(harbor, "create-repo", "proj"))
    bare = harbor.repos / "proj.git"
    (bare / "hooks" / "update").unlink()  # damaged: the re-run puts the hook back
    (bare / "description").write_text("kept\n")
    out = ok(hm(harbor, "create-repo", "proj"))
    assert out["created"] is False
    assert (bare / "hooks" / "update").is_symlink()
    assert (bare / "description").read_text() == "kept\n"
    # an existing repo (made by bootstrap) keeps its main
    git("push", "-q", "origin", "main", cwd=harbor.work, env=harbor.env("coordinator"))
    before = git("--git-dir", str(harbor.bare), "rev-parse", "main").stdout.strip()
    out = ok(hm(harbor, "create-repo", "sandbox"))
    assert out["created"] is False and out["main"] == before


def test_create_repo_rerun_never_leaves_a_repo_without_its_hooks(harbor):
    """Review fix 3: a correct hook symlink is left alone (no unlink/symlink window); a wrong one
    is replaced by rename over it (atomic), with no temporary link left behind."""
    ok(hm(harbor, "create-repo", "proj"))
    hooks = harbor.repos / "proj.git" / "hooks"
    ino = os.lstat(hooks / "update").st_ino
    ok(hm(harbor, "create-repo", "proj"))
    assert os.lstat(hooks / "update").st_ino == ino  # untouched
    (hooks / "post-receive").unlink()
    (hooks / "post-receive").write_text("#!/bin/sh\nexit 0\n")  # a stray regular file
    os.unlink(hooks / "update")
    os.symlink("/bin/true", hooks / "update")  # a wrong link
    ok(hm(harbor, "create-repo", "proj"))
    for h in ("update", "post-receive"):
        assert os.readlink(hooks / h) == str(GATEWAY / "hooks" / h)
    assert not [p.name for p in hooks.iterdir() if ".tmp-" in p.name]


@pytest.mark.parametrize(
    "name",
    [
        "",
        "-x",
        "x-",
        "Foo",
        "a.b",
        "a_b",
        "../x",
        "x/y",
        ".hidden",
        "a" * 64,
        "sandbox.git",
        "a b",
        "--seed-sha",
    ],
)
def test_create_repo_strict_name_check(harbor, name):
    r = hm(harbor, "create-repo", name)
    assert r.returncode in (1, 2), r.stdout  # 2: argparse refuses an option-looking name
    assert not any(p.name.startswith(".create") for p in harbor.repos.iterdir())
    assert sorted(p.name for p in harbor.repos.iterdir()) == ["sandbox.git"]


def test_create_repo_refuses_case_alias_and_non_repo(harbor):
    (harbor.repos / "Other.git").mkdir()
    r = hm(harbor, "create-repo", "other")
    denied(r, "not a plain directory with exactly that name")
    (harbor.repos / "plain.git").mkdir()
    denied(hm(harbor, "create-repo", "plain"), "not a bare repository")


@pytest.mark.parametrize(
    "env",
    [
        {"HARBOR_AGENT": "mini-worker"},
        {"HARBOR_AGENT": "macbook-worker", "HARBOR_VIA_SSH": "1"},
        {"HARBOR_VIA_SSH": "1"},
    ],
)
def test_create_repo_refused_for_worker_identities(harbor, env):
    denied(hm(harbor, "create-repo", "proj", **env), "cannot be recorded from a worker identity")
    assert not (harbor.repos / "proj.git").exists()


def test_worker_key_cannot_reach_create_repo(harbor):
    """harbor-shell gives a worker key git only: `harbor-merge create-repo` is refused."""
    env = harbor.env()
    env["SSH_ORIGINAL_COMMAND"] = "harbor-merge create-repo proj"
    r = subprocess.run([PY, str(SHELL), "mini-worker"], env=env, capture_output=True, text=True)
    assert r.returncode == 1 and "command not allowed" in r.stderr
    assert not (harbor.repos / "proj.git").exists()


def test_create_repo_fails_closed_without_trusted_hooks(harbor, tmp_path):
    """A copy of the gateway whose hooks dir lacks post-receive: no repo is created."""
    gw = tmp_path / "gw"
    gw.mkdir()
    for f in ("harbor-merge", "harbor_common.py", "schema_agent.sql", "risk-policy.json"):
        (gw / f).write_bytes((GATEWAY / f).read_bytes())
        os.chmod(gw / f, 0o700 if f == "harbor-merge" else 0o600)
    (gw / "hooks").mkdir()
    (gw / "hooks" / "update").write_bytes((GATEWAY / "hooks" / "update").read_bytes())
    os.chmod(gw / "hooks" / "update", 0o700)
    env = harbor.env(HARBOR_REPO_READER=ME)
    r = subprocess.run(
        [PY, str(gw / "harbor-merge"), "create-repo", "proj"], env=env, capture_output=True, text=True
    )
    denied(r, "hook post-receive missing")
    assert sorted(p.name for p in harbor.repos.iterdir()) == ["sandbox.git"]


# ---- seeding main from the worker's onboarding branch ----------------------------------------


def _push_onboarding_branch(harbor, repo, agent="mini-worker", branch="task/onboard-1"):
    """The folder's main, pushed by a worker key through the hooks (as harbor-shell would)."""
    url = str(harbor.repos / f"{repo}.git")
    env = harbor.env(agent, via_ssh=True, HARBOR_REPO=repo)
    r = git("push", url, f"main:refs/heads/{branch}", cwd=harbor.work, env=env, check=False)
    assert r.returncode == 0, r.stderr
    return git("rev-parse", "main", cwd=harbor.work).stdout.strip()


def test_seed_creates_main_once_from_the_worker_branch(harbor):
    ok(hm(harbor, "create-repo", "proj"))
    sha = _push_onboarding_branch(harbor, "proj")
    out = ok(hm(harbor, "create-repo", "proj", "--seed-branch", "task/onboard-1", "--seed-sha", sha))
    assert out["seeded"] is True and out["main"] == sha
    bare = harbor.repos / "proj.git"
    assert git("--git-dir", str(bare), "rev-parse", "refs/heads/main").stdout.strip() == sha
    # the push went through the update hook as the local coordinator
    assert ("coordinator", 0, "refs/heads/main", "allowed") in [r[:4] for r in harbor.audit()]
    assert f"user:{ME} allow read" in acl(next((bare / "objects").rglob("*.pack"), bare / "HEAD"))
    # idempotent: same sha again is fine, a different sha is refused (main never moves here)
    again = ok(hm(harbor, "create-repo", "proj", "--seed-branch", "task/onboard-1", "--seed-sha", sha))
    assert again["seeded"] is False and again["main"] == sha
    harbor.commit("more.txt")
    sha2 = _push_onboarding_branch(harbor, "proj", branch="task/onboard-2")
    r = hm(harbor, "create-repo", "proj", "--seed-branch", "task/onboard-2", "--seed-sha", sha2)
    denied(r, "a repo is seeded only once")


def test_seed_checks_tip_owner_and_options(harbor):
    ok(hm(harbor, "create-repo", "proj"))
    sha = _push_onboarding_branch(harbor, "proj")
    denied(
        hm(harbor, "create-repo", "proj", "--seed-branch", "task/onboard-1", "--seed-sha", "b" * 40), "tip"
    )
    denied(hm(harbor, "create-repo", "proj", "--seed-branch", "task/none", "--seed-sha", sha), "tip missing")
    denied(
        hm(harbor, "create-repo", "proj", "--seed-branch", "main", "--seed-sha", sha), "invalid seed branch"
    )
    denied(hm(harbor, "create-repo", "proj", "--seed-sha", sha), "go together")
    r = hm(harbor, "create-repo", "proj", "--seed-b", "task/onboard-1")  # no abbreviations
    assert r.returncode == 2


# ---- the door (harbor-shell coordinator-merge) -----------------------------------------------


def _shell_module():
    loader = importlib.machinery.SourceFileLoader("harbor_shell_w7", str(SHELL))
    spec = importlib.util.spec_from_loader("harbor_shell_w7", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_door_accepts_exactly_create_repo_and_its_options():
    mod = _shell_module()
    assert mod.parse_merge("harbor-merge create-repo proj") == ["create-repo", "proj"]
    cmd = f"harbor-merge create-repo proj --seed-branch task/onboard-1 --seed-sha {SHA40}"
    assert mod.parse_merge(cmd)[-1] == SHA40
    for bad in (
        "harbor-merge create-repo proj --seed-b task/x",  # abbreviation
        f"harbor-merge create-repo proj --seed-sha={SHA40}",  # --x=y
        "harbor-merge create-repo proj --seed-branch",  # missing value
        "harbor-merge create-repo proj --seed-branch --seed-sha",  # option-looking value
        "harbor-merge create-repo proj -- --seed-sha x",
        "harbor-merge create-repo proj --task-id 1",  # another subcommand's flag
        "harbor-merge create-repo proj --output-file /etc/passwd",
        "harbor-merge create-repos proj",  # unknown subcommand
        "harbor-merge delete-repo proj",
    ):
        with pytest.raises(ValueError):
            mod.parse_merge(bad)


def test_door_runs_create_repo_end_to_end(harbor):
    env = harbor.env(HARBOR_REPO_READER=ME)
    env["SSH_ORIGINAL_COMMAND"] = "harbor-merge create-repo door-made"
    r = subprocess.run([PY, str(SHELL), "coordinator-merge"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["created"] is True
    assert (harbor.repos / "door-made.git" / "hooks" / "update").is_symlink()


# ---- Python 3.9 (the mini's /usr/bin/python3) ------------------------------------------------


def test_gateway_programs_compile_under_system_python():
    files = [
        GATEWAY / f
        for f in (
            "harbor-merge",
            "harbor-shell",
            "harbor_common.py",
            "harbor-backup-serve",
            "hooks/update",
            "hooks/post-receive",
        )
    ]
    code = (
        "import sys\n"
        "assert sys.version_info[:2] == (3, 9), sys.version\n"
        "for f in sys.argv[1:]:\n"
        "    compile(open(f, encoding='utf-8').read(), f, 'exec')\n"
    )
    r = subprocess.run([PY, "-I", "-c", code, *map(str, files)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
