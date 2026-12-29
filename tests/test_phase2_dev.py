"""Phase 2 write-capable dev tasks: worktree + branch from the gateway, Claude constrained to the
worktree, commit and push through the real gateway hooks as the worker identity, GIT_CONFIG_GLOBAL
isolation. Offline: fake claude, a local bare repo with harbor-shell + hooks, a fake ssh that maps
the presented key file to an agent like authorized_keys does."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import pytest
from conftest import GATEWAY, PY, Harbor, git
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness

from agent_harbor.worker import runner_dev
from agent_harbor.worker.daemon import WorkerDaemon

REPO = "agent-harbor-sandbox"


class DevWorld:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        (tmp_path / "gw").mkdir()
        (tmp_path / "coord").mkdir()
        self.gw = Harbor(tmp_path / "gw", repo=REPO)
        assert self.gw.push("main", agent="coordinator").returncode == 0
        self.main_sha = git("rev-parse", "HEAD", cwd=self.gw.work).stdout.strip()
        self.h = Harness(tmp_path / "coord")
        self.log = tmp_path / "claude-calls.jsonl"
        monkeypatch.setenv("FAKE_CLAUDE_LOG", str(self.log))
        monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
        monkeypatch.delenv("FAKE_CLAUDE_VERSION", raising=False)
        # The owner's personal git config: it must never be used by a worker (if it were, the
        # insteadOf would send every gateway URL to a nonexistent place and the helper would run)
        self.personal = tmp_path / "personal.gitconfig"
        self.personal.write_text(
            "[user]\n\tname = Owner Personal\n\temail = personal@example.com\n"
            "[credential]\n\thelper = store --file=/nonexistent/creds\n"
            '[url "file:///nonexistent/"]\n\tinsteadOf = harbor@mini:\n'
        )
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(self.personal))
        monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/personal-agent.sock")

    def fake_ssh(self, keys: dict[str, str]) -> str:
        """ssh stand-in: the key given with -i decides the agent (authorized_keys forced command)."""
        script = self.tmp / "fake-gw-ssh"
        env = {k: v for k, v in self.gw.env().items() if k.startswith("HARBOR_")}
        env["PATH"] = "/usr/bin:/bin"
        env["HOME"] = str(self.tmp)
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
        return str(script)

    def worker(self, token: str, agent: str, **kw) -> WorkerDaemon:
        cfg = self.h.worker_cfg(dev_enabled=True, **kw)
        ssh = self.fake_ssh({str(cfg.ssh_key): agent})
        cfg = self.h.worker_cfg(
            dev_enabled=True,
            git_ssh_command=f"{ssh} -i {cfg.ssh_key} -o IdentitiesOnly=yes -o BatchMode=yes",
            **kw,
        )
        d = WorkerDaemon(cfg, self.h.client(token))
        d.register()
        return d

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text().splitlines() if '"-p"' in x]

    def dev_task(self, objective: str, target="macbook-worker", project=REPO) -> int:
        thread = 5 if target == "macbook-worker" else 6
        key = "macbook" if target == "macbook-worker" else "mac_mini"
        self.h.db.save_topic(AUTH, key, thread, key, target)
        conv = self.h.db.conversation_for(AUTH, thread, key, key, target)
        return self.h.db.create_task(conv["conversation_id"], objective, target, kind="dev", project=project)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return DevWorld(tmp_path, monkeypatch)


def test_dev_task_creates_worktree_branch_and_pushes_as_worker(world):
    tid = world.dev_task("please edit docs/notes.md")
    branch = world.h.db.task(tid)["branch"]
    assert branch == "task/0001-please-edit-docs-notes-md"
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    res = d.run_once()
    assert res["status"] == "completed", world.h.db.task(tid)["error"]
    wt = d.cfg.dev_root / REPO / "worktrees" / "task-0001"
    assert (wt / "docs" / "notes.md").read_text() == "edited by fake claude\n"
    assert git("symbolic-ref", "--short", "HEAD", cwd=wt).stdout.strip() == branch
    t = world.h.db.task(tid)
    sha = t["commit_sha"]
    assert t["status"] == "completed" and t["base_sha"] == world.main_sha and len(sha) == 40
    # the branch is on the authoritative gateway at exactly the reported sha
    on_gw = git("--git-dir", str(world.gw.bare), "rev-parse", f"refs/heads/{branch}").stdout.strip()
    assert on_gw == sha
    # pushed as the right identity: the gateway recorded the worker that owns the key
    assert world.gw.owners() == [(REPO, f"refs/heads/{branch}", "macbook-worker")]
    assert ("macbook-worker", 1, f"refs/heads/{branch}", "allowed") in [
        (a, v, r, dcs) for a, v, r, dcs, _ in world.gw.audit()
    ]
    author = git("--git-dir", str(world.gw.bare), "log", "-1", "--format=%an <%ae>", sha).stdout.strip()
    assert author == "macbook-worker <macbook-worker@agent-harbor.invalid>"
    msg = git("--git-dir", str(world.gw.bare), "log", "-1", "--format=%B", sha).stdout
    assert msg.startswith("Task 0001: please edit docs/notes.md") and "Execution: 1:1" in msg
    # main untouched; reply names branch and sha; execution row records it
    assert git("--git-dir", str(world.gw.bare), "rev-parse", "main").stdout.strip() == world.main_sha
    reply = [r["text"] for r in world.h.db.outbound() if r["kind"] == "agent:macbook-worker"][-1]
    assert f"Branch {branch} at {sha[:12]} pushed for review" in reply
    ex = world.h.db.execution(1)
    assert ex["commit_sha"] == sha and ex["branch"] == branch and ex["base_sha"] == world.main_sha
    # the journal has the checkpoints that matter for reconciliation
    names = [c["name"] for c in d.journal.checkpoints(1)]
    assert names[:2] == ["started", "worktree"] and names[-2:] == ["committed", "pushed"]


def test_dev_claude_runs_unsandboxed_in_the_worktree(world):
    world.dev_task("please edit a.txt")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "completed"
    (call,) = world.calls()
    a = call["argv"]
    wt = str(d.cfg.dev_root / REPO / "worktrees" / "task-0001")
    assert call["cwd"] == wt
    # sandbox removed (2026-10-26): full access as the user, audited, no auto-update
    assert "--dangerously-skip-permissions" in a and "--strict-mcp-config" in a
    for gone in ("--restricted", "--permission-mode", "--tools", "--allowedTools", "--disallowedTools"):
        assert gone not in a
    settings = json.loads(a[a.index("--settings") + 1])
    assert "sandbox" not in settings and settings["hooks"]["PreToolUse"][0]["matcher"] == "*"
    assert "--resume" not in a and call["env"]["DISABLE_AUTOUPDATER"] == "1"
    tmp = d.cfg.dev_root / REPO / "tmp" / "task-0001"
    assert call["env"]["TMPDIR"] == str(tmp) and call["env"]["UV_CACHE_DIR"] == str(tmp / "uv-cache")


def test_git_config_global_isolation(world):
    world.dev_task("please edit b.txt and commit")  # the model commits itself, like Bash(git commit)
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "completed", world.h.db.task(1)["error"]
    (call,) = world.calls()
    env = call["env"]
    # the model's git: a per-task copy of the worker identity config (hygiene: the worker's own
    # config in ~/agent-system is never the one the model's git uses)
    tmp = d.cfg.dev_root / REPO / "tmp" / "task-0001"
    assert env["GIT_CONFIG_GLOBAL"] == str(tmp / "gitconfig") != str(world.personal)
    assert (tmp / "gitconfig").read_text() == d.cfg.git_config_path.read_text()
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_SSH_COMMAND"] == "/usr/bin/false"  # the model's git is pointed away from remotes
    assert env["SSH_AUTH_SOCK"] is None
    cfg_text = d.cfg.git_config_path.read_text()
    assert "helper =\n" in cfg_text and "Owner" not in cfg_text and "include" not in cfg_text
    assert oct(d.cfg.git_config_path.stat().st_mode & 0o777) == "0o600"
    wenv = runner_dev.git_env(d.cfg)
    assert "SSH_AUTH_SOCK" not in wenv and wenv["GIT_CONFIG_GLOBAL"] == str(d.cfg.git_config_path)
    wt = d.cfg.dev_root / REPO / "worktrees" / "task-0001"
    helpers = subprocess.run(
        ["git", "config", "--get-all", "credential.helper"], cwd=wt, env=wenv, capture_output=True, text=True
    ).stdout
    assert helpers.strip() == ""
    sha = world.h.db.task(1)["commit_sha"]
    log = git("--git-dir", str(world.gw.bare), "log", "--format=%an|%cn", f"{world.main_sha}..{sha}").stdout
    assert log.strip() and all(line == "macbook-worker|macbook-worker" for line in log.strip().splitlines())


def test_dev_push_uses_the_workers_own_key(world):
    world.dev_task("please edit c.txt")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    # the gateway knows only the mini's key: the MacBook's key is refused, nothing is pushed
    other = world.tmp / "mini-key"
    ssh = world.fake_ssh({str(other): "mini-worker"})
    d.cfg = replace(d.cfg, git_ssh_command=f"{ssh} -i {d.cfg.ssh_key} -o IdentitiesOnly=yes")
    assert d.run_once()["status"] == "failed"
    assert "workspace setup failed" in world.h.db.task(1)["error"]
    refs = git("--git-dir", str(world.gw.bare), "for-each-ref", "--format=%(refname)").stdout.split()
    assert refs == ["refs/heads/main"] and world.calls() == []


def test_dev_changes_outside_allowed_paths_are_not_pushed(world):
    world.h.db.register_project("docs-only", REPO, "main", ["docs/*"])
    world.dev_task("please edit src/evil.py", project="docs-only")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "failed"
    t = world.h.db.task(1)
    assert "outside the allowed paths" in t["error"] and "src/evil.py" in t["error"]
    refs = git("--git-dir", str(world.gw.bare), "for-each-ref", "--format=%(refname)").stdout.split()
    assert refs == ["refs/heads/main"]


def test_dev_task_refused_when_worker_policy_disables_it(world):
    world.dev_task("please edit d.txt", target="mini-worker")
    cfg = world.h.worker_cfg()  # dev_enabled False (default)
    d = WorkerDaemon(cfg, world.h.client(MINI_TOKEN))
    d.register()
    # not advertised, so the coordinator does not even lease it to this worker
    assert d.run_once() is None
    assert world.h.db.task(1)["status"] == "queued"
    # and the runner refuses on its own if handed one anyway
    res = runner_dev.run_dev_task(cfg, {"task_id": 1}, "Mac mini Agent")
    assert not res.ok and "disabled" in res.error
    assert world.calls() == [] and not (cfg.dev_root / REPO).exists()


def test_dev_rejects_bad_names_from_the_lease(world):
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    base = {
        "task_id": 3,
        "execution_id": 1,
        "fencing_token": 1,
        "agent_id": "macbook-worker",
        "prompt": "x",
        "project": {"name": REPO, "gateway_repo": REPO, "default_branch": "main", "allowed_paths": ["*"]},
    }
    for bad in (
        {"branch": "task/0004-other-task"},
        {"branch": "main"},
        {"branch": "task/0003-x", "project": dict(base["project"], gateway_repo="../etc")},
        {"branch": "task/0003-x", "project": dict(base["project"], name="Bad Name")},
    ):
        res = runner_dev.run_dev_task(d.cfg, dict(base, **bad), "MacBook Agent")
        assert not res.ok and "workspace setup failed" in res.error, bad
    assert world.calls() == []


def test_dev_worktree_reused_on_retry_and_push_is_idempotent(world):
    world.dev_task("please edit e.txt")
    d = world.worker(MACBOOK_TOKEN, "macbook-worker")
    assert d.run_once()["status"] == "completed"
    first = world.h.db.task(1)["commit_sha"]
    # The owner retries a completed task's twin: same branch, same worktree, new commit on top
    with world.h.db.tx() as c:
        c.execute("UPDATE task SET status='failed' WHERE task_id=1")
    assert world.h.db.retry_task(1, actor=f"telegram:{AUTH}")[0]
    assert d.run_once()["status"] == "completed"
    second = world.h.db.task(1)["commit_sha"]
    assert second != first
    parents = git("--git-dir", str(world.gw.bare), "rev-list", "--parents", "-n", "1", second).stdout.split()
    assert parents[1] == first
    assert world.gw.owners() == [(REPO, "refs/heads/task/0001-please-edit-e-txt", "macbook-worker")]
