"""Write-capable development task (task kind `dev`), still behind policy.

For a leased dev task on a registered project the worker:

1. clones the project once from the authoritative gateway (`<gateway_host>:<repo>`, harbor-shell
   with the worker's own SSH key) into `~/agent-workspaces/<project>/repo.git` and fetches;
2. creates the dedicated worktree `~/agent-workspaces/<project>/worktrees/task-<id>` on branch
   `task/<id>-<slug>` from the project's default branch;
3. runs Claude Code there (cwd = the worktree) with full access as the worker's unix user
   (`--dangerously-skip-permissions`, no OS sandbox since the night of 2026-10-26; every tool
   call is in the audit log, see worker/session.py and the design notes);
4. checks that the model did not repoint the worktree's `.git` / gitdir, plant dangerous
   repo-local git config, plant symlinks / hard links / special files in the gitdir, or move HEAD
   off the task branch; rebuilds the index from HEAD's tree; then commits what changed as the
   worker identity (hooks and fsmonitor forced off on the command line), refuses changes outside
   the allowed paths, and pushes the branch through the gateway; reports branch + sha.

The worker never follows a symlink in a path the model writes (the worktree, its gitdir, the
per-task TMPDIR): the TMPDIR is deleted (without following links) and recreated on every run with
files opened O_CREAT|O_EXCL|O_NOFOLLOW, and the gitdir is scanned before every worker git call
that could write into it. These checks keep the worker's own commit/push honest (no hooks,
filters or redirected remotes planted by the model run in the worker's git); they are not a
confinement of the model, which can do anything the worker's user can.

Git always runs with a worker-specific GIT_CONFIG_GLOBAL (identity only, empty credential helper),
GIT_CONFIG_NOSYSTEM=1 and GIT_SSH_COMMAND pointing at the worker key, so the owner's personal
GitHub credentials are never used. The model's own git is pointed away from any remote
(GIT_SSH_COMMAND=/usr/bin/false) so the normal path is that only the worker pushes; with full
access this is a convention, not a boundary: the review gate is enforced at the gateway on
machine identities (a model on one machine cannot act as the other machine's reviewer).
"""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

from agent_harbor.claude_result import session_error
from agent_harbor.worker import runner_claude
from agent_harbor.worker.runner_claude import LEASE_LOST, RunResult, Tick, VersionMismatch
from agent_harbor.worker.settings import WorkerConfig

PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
BRANCH_RE = re.compile(r"task/[0-9]{4,}-[a-z0-9][a-z0-9-]{0,59}")
DEFAULT_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
AGENT_RE = re.compile(r"[a-z0-9-]{1,40}")
_KEEP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "USER", "LOGNAME", "SHELL")

# Repo-local git config keys that would run code or redirect traffic in the worker's own git.
_FORBIDDEN_CONFIG = (
    "core.hookspath",
    "core.sshcommand",
    "core.fsmonitor",
    "core.gitproxy",
    "core.askpass",
    "core.editor",
    "core.pager",
    "alias.*",
    "include.*",
    "includeif.*",
    "filter.*",
    "diff.*.textconv",
    "diff.*.command",
    "merge.*.driver",
    "credential.*",
    "url.*",
    "remote.*.uploadpack",
    "remote.*.receivepack",
    "remote.*.proxy",
    "http.*",
    "protocol.*",
    "gpg.*",
)
# Always on the worker's own git command line: hooks and fsmonitor cannot run whatever any config
# file says (command-line -c beats repo-local config).
GIT_SAFE_ARGS = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "credential.helper=",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "protocol.file.allow=never",
    "-c",
    "core.logAllRefUpdates=false",  # no new reflogs in the model-writable gitdir
)


class DevError(RuntimeError):
    pass


def write_git_config(cfg: WorkerConfig, agent_id: str) -> Path:
    """The worker's GIT_CONFIG_GLOBAL: its identity, no credential helper, no includes."""
    if not AGENT_RE.fullmatch(agent_id):
        raise DevError("invalid agent id")
    path = cfg.git_config_path
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    content = (
        "# Agent Harbor worker git config (GIT_CONFIG_GLOBAL), rewritten by the worker on every dev task.\n"
        "[user]\n"
        f"\tname = {agent_id}\n"
        f"\temail = {agent_id}@agent-harbor.invalid\n"
        "[credential]\n"
        "\thelper =\n"
        "[core]\n"
        "\thooksPath = /dev/null\n"
        "[commit]\n"
        "\tgpgsign = false\n"
        "[advice]\n"
        "\tdetachedHead = false\n"
    )
    tmp = path.with_suffix(".tmp")
    tmp.write_text(content)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def git_env(cfg: WorkerConfig) -> dict[str, str]:
    """Environment for the worker's own git: minimal, isolated, the worker key for the gateway."""
    env = {k: v for k, v in os.environ.items() if k in _KEEP_ENV}
    env.update(
        {
            "GIT_CONFIG_GLOBAL": str(cfg.git_config_path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/usr/bin/false",
            "SSH_ASKPASS": "/usr/bin/false",
            "GIT_SSH_COMMAND": cfg.ssh_command(),
        }
    )
    return env


def task_tmp_dir(cfg: WorkerConfig, project: str, task_id: int) -> Path:
    """Per-task TMPDIR (also the uv cache and the model's git config): outside the worktree, so
    nothing in it is committed, and the only writable place besides the worktree and its gitdir."""
    return cfg.dev_root / project / "tmp" / f"task-{int(task_id):04d}"


def remove_tree_nofollow(path: Path) -> None:
    """Delete `path` (a file, a symlink or a directory tree) without following any symlink: a link
    is unlinked, never its target. Missing is fine."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        if not shutil.rmtree.avoids_symlink_attacks:
            raise DevError("shutil.rmtree can follow symlinks on this platform; refusing")
        shutil.rmtree(path)
    else:
        os.unlink(path)


def write_new_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Create `path` exclusively: fails if anything (a planted symlink included) is already there."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def prepare_task_tmp(cfg: WorkerConfig, project: str, task_id: int) -> Path:
    """A fresh per-task TMPDIR on every run (a /retry reuses the task id): whatever the model left in
    the old one, symlinks included, is deleted without being followed, then the directory and the
    model's gitconfig copy are created exclusively."""
    tmp = task_tmp_dir(cfg, project, task_id)
    tmp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if tmp.parent.is_symlink() or not tmp.parent.is_dir():
        raise DevError(f"{tmp.parent} is not a plain directory; refusing")
    remove_tree_nofollow(tmp)
    os.mkdir(tmp, 0o700)
    os.mkdir(tmp / "uv-cache", 0o700)
    # The model's git gets a copy of the worker identity config; it may change the copy, which only
    # affects its own git (the worker always uses cfg.git_config_path).
    write_new_file(tmp / "gitconfig", cfg.git_config_path.read_bytes())
    return tmp


def model_env(cfg: WorkerConfig, task_tmp: Path) -> dict[str, str]:
    """Environment for Claude in a dev worktree: the runner's token-free env, an isolated git
    config, git pointed away from remotes (no SSH agent, GIT_SSH_COMMAND=/usr/bin/false) and the
    per-task TMPDIR / uv cache. Hygiene, not confinement (the model has full user access)."""
    env = runner_claude._child_env()
    for k in (
        "SSH_AUTH_SOCK",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_COMMON_DIR",
        "VIRTUAL_ENV",
    ):
        env.pop(k, None)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": str(task_tmp / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/usr/bin/false",
            "GIT_SSH_COMMAND": "/usr/bin/false",
            "TMPDIR": str(task_tmp),
            "UV_CACHE_DIR": str(task_tmp / "uv-cache"),
            "PIP_CACHE_DIR": str(task_tmp / "pip-cache"),
        }
    )
    return env


def _git(args: list[str], cwd: Path, env: dict[str, str], timeout: int = 300) -> str:
    try:
        proc = subprocess.run(
            ["git", *GIT_SAFE_ARGS, *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DevError(f"git {args[0]} failed: {e}") from e
    if proc.returncode != 0:
        tail = " | ".join((proc.stderr or proc.stdout).strip().splitlines()[-3:])
        raise DevError(f"git {args[0]} failed (exit {proc.returncode}): {tail}"[:1000])
    return proc.stdout


def _git_rc(args: list[str], cwd: Path, env: dict[str, str]) -> int:
    return subprocess.run(
        ["git", *GIT_SAFE_ARGS, *args], cwd=cwd, env=env, capture_output=True, check=False, timeout=300
    ).returncode


def _checkpoint(tick: Tick, name: str, detail: str | None = None) -> None:
    hook = getattr(tick, "checkpoint", None)
    if hook is not None:
        hook(name, detail)


def worktree_path(cfg: WorkerConfig, project: str, task_id: int) -> Path:
    return cfg.dev_root / project / "worktrees" / f"task-{int(task_id):04d}"


def select_gateway_host(cfg: WorkerConfig, repo_name: str, env: dict[str, str], cwd: Path) -> str:
    """Review S3: the first gateway candidate that answers (LAN name first, Tailscale IP next).
    One candidate: used as is, nothing probed. The probe is a read-only `git ls-remote` through
    harbor-shell (an allowed upload-pack, so no denied entry in the gateway audit) with a short
    ssh ConnectTimeout; StrictHostKeyChecking stays the default, so a host missing from
    known_hosts fails like an unreachable one."""
    hosts = cfg.gateway_candidates()
    if len(hosts) == 1:
        return hosts[0]
    probe_env = dict(env)
    timeout_s = int(cfg.gateway_connect_timeout_s)
    probe_env["GIT_SSH_COMMAND"] = f"{env['GIT_SSH_COMMAND']} -o ConnectTimeout={timeout_s}"
    errors = []
    for host in hosts:
        try:
            argv = ["ls-remote", "--quiet", f"{host}:{repo_name}", "HEAD"]
            _git(argv, cwd, probe_env, timeout=timeout_s * 3 + 10)
            return host
        except DevError as e:
            errors.append(f"{host}: {e}"[:300])
    raise DevError("no gateway host answered: " + "; ".join(errors))


def gateway_remote(cfg: WorkerConfig, repo: Path, repo_name: str, env: dict[str, str]) -> str:
    """The bare clone's origin URL, checked to be `<one of the gateway candidates>:<repo_name>`
    (it was set by ensure_clone to the host that answered for this task)."""
    url = _git(["config", "--get", "remote.origin.url"], repo, env).strip()
    if url not in {f"{h}:{repo_name}" for h in cfg.gateway_candidates()}:
        raise DevError("remote.origin.url no longer points at the gateway")
    return url


def ensure_clone(cfg: WorkerConfig, project: dict, env: dict[str, str]) -> Path:
    """The project's bare clone from the gateway (created once), freshly fetched: every task starts
    from the current authoritative main (a merge is picked up on the next task). With several
    gateway candidates, origin is pointed at the one that answered now (only ever one of them)."""
    name, repo_name, default = project["name"], project["gateway_repo"], project["default_branch"]
    if not PROJECT_RE.fullmatch(name) or not PROJECT_RE.fullmatch(repo_name):
        raise DevError("invalid project or repository name")
    if not DEFAULT_BRANCH_RE.fullmatch(default):
        raise DevError("invalid branch name")
    proj_dir = cfg.dev_root / name
    repo = proj_dir / "repo.git"
    proj_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    remote = f"{select_gateway_host(cfg, repo_name, env, proj_dir)}:{repo_name}"
    if not (repo / "HEAD").exists():
        _git(["clone", "--bare", "--quiet", remote, str(repo)], proj_dir, env, timeout=900)
        _git(["config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"], repo, env)
    else:
        current = _git(["config", "--get", "remote.origin.url"], repo, env).strip()
        if current not in {f"{h}:{repo_name}" for h in cfg.gateway_candidates()}:
            raise DevError(f"{repo} does not point at the gateway remote; refusing to use it")
        if current != remote:  # same gateway, the other path (LAN <-> Tailscale)
            _git(["config", "remote.origin.url", remote], repo, env)
    _git(["fetch", "--quiet", "--prune", "origin"], repo, env, timeout=900)
    return repo


def _ref_exists(repo: Path, ref: str, env: dict[str, str]) -> bool:
    return _git_rc(["show-ref", "--verify", "--quiet", ref], repo, env) == 0


def prepare_worktree(cfg: WorkerConfig, task: dict, env: dict[str, str]) -> tuple[Path, str]:
    """Clone/fetch from the gateway and create (or reuse) the task's worktree. Returns (path, base).

    A follow-up task (review requested changes) carries `origin_task_id`: it continues that task's
    branch in that task's worktree, starting from the branch tip on the gateway."""
    project = task["project"]
    name, default = project["name"], project["default_branch"]
    branch = task["branch"]
    if not BRANCH_RE.fullmatch(branch or ""):
        raise DevError("invalid branch name")
    owner_task = int(task.get("origin_task_id") or task["task_id"])
    if not branch.startswith(f"task/{owner_task:04d}-"):
        raise DevError("branch does not belong to this task")
    repo = ensure_clone(cfg, project, env)
    upstream = f"refs/remotes/origin/{default}"
    remote_branch = f"refs/remotes/origin/{branch}"
    wt = worktree_path(cfg, name, owner_task)
    if wt.exists():
        # a worktree a model ran in before: check its .git / gitdir and the repo config before
        # running any git inside it
        verify_git_layout(repo, wt)
        check_repo_config(repo, wt)
        secure_gitdir(repo, wt)
        head = _git(["symbolic-ref", "--short", "HEAD"], wt, env).strip()
        if head != branch:
            raise DevError(f"{wt} is on {head}, not {branch}")
        if task.get("origin_task_id") and _ref_exists(repo, remote_branch, env):
            # the gateway tip is what was reviewed: build on it (fast-forward only, never discard)
            _git(["merge", "--ff-only", "--quiet", remote_branch], wt, env)
    elif task.get("origin_task_id") and not _ref_exists(repo, f"refs/heads/{branch}", env):
        if not _ref_exists(repo, remote_branch, env):
            raise DevError(f"{branch} does not exist on the gateway; nothing to follow up on")
        wt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _git(["worktree", "add", "--quiet", "-b", branch, str(wt), remote_branch], repo, env)
    else:
        wt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if _ref_exists(repo, f"refs/heads/{branch}", env):
            _git(["worktree", "add", "--quiet", str(wt), branch], repo, env)
        else:
            base = _git(["rev-parse", "--verify", f"{upstream}^{{commit}}"], repo, env).strip()
            _git(["worktree", "add", "--quiet", "-b", branch, str(wt), base], repo, env)
        verify_git_layout(repo, wt)  # git named the gitdir as expected
    base = _git(["merge-base", "HEAD", upstream], wt, env).strip()
    return wt, base


def expected_gitdir(repo: Path, wt: Path) -> Path:
    return repo / "worktrees" / wt.name


def verify_git_layout(repo: Path, wt: Path) -> None:
    """The worktree's `.git` file, and the gitdir's `gitdir` / `commondir` back-pointers, are
    exactly what `git worktree add` wrote. The model can write the worktree and its gitdir, so it
    could otherwise point the worker's own commit/push at another repository or config."""
    gitdir = expected_gitdir(repo, wt)
    real_gitdir, real_wt = expected_gitdir(repo.resolve(), wt.resolve()), wt.resolve()
    checks = (
        (wt / ".git", {f"gitdir: {gitdir}", f"gitdir: {real_gitdir}"}),
        (gitdir / "gitdir", {str(wt / ".git"), str(real_wt / ".git")}),
        (gitdir / "commondir", {"../.."}),
    )
    for path, want in checks:
        if path.is_symlink() or not path.is_file():
            raise DevError(f"{path} is not a regular file; refusing to use the worktree")
        try:
            got = path.read_text().strip()
        except (OSError, UnicodeDecodeError) as e:
            raise DevError(f"cannot read {path}: {e}") from e
        if got not in want:
            raise DevError(f"{path} was changed; refusing to use the worktree")
    for d in (gitdir, repo, wt):
        if d.is_symlink():
            raise DevError(f"{d} is a symlink; refusing to use the worktree")


def secure_gitdir(repo: Path, wt: Path) -> None:
    """The model can write the worktree's gitdir, and the worker's git writes into it (index,
    COMMIT_EDITMSG, reflogs). Refuse any symlink, hard link (a link to e.g.
    ~/.ssh/authorized_keys would be appended to) or special file (a FIFO would hang git) anywhere in
    it, then delete the per-worktree reflogs (core.logAllRefUpdates=false keeps them from coming
    back)."""
    gitdir = expected_gitdir(repo, wt)
    st = os.lstat(gitdir)
    if not stat.S_ISDIR(st.st_mode):
        raise DevError(f"{gitdir} is not a directory; refusing to use the worktree")

    def boom(e: OSError) -> None:
        raise DevError(f"cannot scan {gitdir}: {e}")

    for dirpath, dirnames, filenames in os.walk(gitdir, followlinks=False, onerror=boom):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                raise DevError(f"{p} is a symlink; refusing to run git in the worktree")
            if stat.S_ISDIR(st.st_mode):
                continue
            if not stat.S_ISREG(st.st_mode):
                raise DevError(f"{p} is not a regular file; refusing to run git in the worktree")
            if st.st_nlink > 1:
                raise DevError(f"{p} is a hard link; refusing to run git in the worktree")
    remove_tree_nofollow(gitdir / "logs")


def verify_head(wt: Path, env: dict[str, str], branch: str, base: str) -> None:
    """HEAD is still the symbolic ref refs/heads/<task branch> and descends from the recorded base
    (the model can write gitdir/HEAD)."""
    try:
        ref = _git(["symbolic-ref", "-q", "HEAD"], wt, env).strip()
    except DevError:
        ref = "(detached)"
    if ref != f"refs/heads/{branch}":
        raise DevError(f"HEAD was moved off the task branch (to {ref[:120]}); refusing to commit")
    if _git_rc(["merge-base", "--is-ancestor", base, "HEAD"], wt, env) != 0:
        raise DevError("HEAD no longer descends from the task's base commit; refusing to commit")


def reset_index(repo: Path, wt: Path, env: dict[str, str]) -> None:
    """Throw away the index the model could have written (staged blobs that are not in the tree,
    skip-worktree / assume-unchanged bits) and rebuild it from HEAD's tree; `add -A` then stages
    exactly what is in the worktree."""
    remove_tree_nofollow(expected_gitdir(repo, wt) / "index")
    _git(["read-tree", "HEAD"], wt, env)


def forbidden_config_keys(names: list[str]) -> list[str]:
    """Keys (as `git config --name-only` prints them) that the worker refuses in repo config."""
    bad = []
    for name in names:
        low = name.strip().lower()
        if low and any(fnmatch.fnmatchcase(low, pat) for pat in _FORBIDDEN_CONFIG):
            bad.append(name.strip())
    return bad


def _config_names(path: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "config", "--file", str(path), "--no-includes", "--list", "--name-only", "-z"],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": "/nonexistent",
        },
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        raise DevError(f"cannot parse git config {path}; refusing to use it")
    return [n for n in proc.stdout.split("\0") if n]


def check_repo_config(repo: Path, wt: Path) -> None:
    """Refuse repo-local (and per-worktree) git config that could run code or redirect the
    worker's own git: hooks, ssh command, fsmonitor, aliases, includes, filters, textconv,
    credential helpers, URL rewrites and similar (see _FORBIDDEN_CONFIG)."""
    gitdir = expected_gitdir(repo, wt)
    files = [repo / "config", gitdir / "config.worktree", gitdir / "config"]
    for f in files:
        if f.is_symlink():
            raise DevError(f"{f} is a symlink; refusing to use the repository")
        if not f.exists():
            continue
        bad = forbidden_config_keys(_config_names(f))
        if bad:
            raise DevError(f"{f} sets {', '.join(sorted(set(bad))[:10])}; refusing to run git with it")


def system_brief(task: dict, agent_label: str) -> str:
    p = task["project"]
    allowed = ", ".join(p.get("allowed_paths") or ["*"])
    follow = (
        " This is a follow-up: an independent reviewer (or Owner) asked for the changes listed in the "
        "task; the branch already contains the earlier work."
        if task.get("origin_task_id")
        else ""
    )
    if task.get("resumed_after_restart"):  # 0143c: resume.lease_note
        follow += (
            " An earlier attempt at this task was cut off by a restart before it finished; this worktree "
            "and branch still hold whatever it changed. Start with `git status` and `git diff` to see "
            "that work, keep what is right and continue from there instead of starting over."
        )
    return (
        f"You are the {agent_label} in Owner's Agent Harbor, working on a development task for the "
        f"project {p['name']} in a dedicated git worktree (your working directory) on branch "
        f"{task['branch']}. Only change files matching: {allowed}. You have full access as the user on this "
        "machine and every tool call is audited; stay inside the worktree and $TMPDIR unless the task "
        "needs more (use `uv run pytest` for tests). Do not commit, push or "
        "change git config: when you finish, the worker commits your changes and pushes the branch "
        "for an independent review. End with a short summary of what changed and which tests you ran. "
        "Project memory: the project's CONTEXT.md and DECISIONS.md as merged on main are in your "
        "context. If this change makes or reverses a decision, record it in DECISIONS.md in this "
        "worktree (date, decision, reason, what it supersedes); like code, it reaches main only "
        "through review."
    ) + follow


def build_command(cfg: WorkerConfig, task: dict, wt: Path, brief: str) -> list[str]:
    """The dev run's own flags; runner_claude._invoke adds --dangerously-skip-permissions, the
    audit hook, the catalog's MCP servers and skills, and DISABLE_AUTOUPDATER=1."""
    prompt = task["prompt"]
    safe_prompt = " " + prompt if prompt.startswith("-") else prompt
    cmd = [
        cfg.claude_bin,
        "-p",
        safe_prompt,
        "--output-format",
        "json",
        "--model",
        cfg.model,
        "--append-system-prompt",
        brief,
    ]
    return cmd  # task 0143b: no turn or dollar limit; dev_run_timeout_s stays


def changed_paths(wt: Path, base: str, env: dict[str, str]) -> list[str]:
    out = _git(["diff", "--name-only", "-z", base, "HEAD"], wt, env)
    return [p for p in out.split("\0") if p]


def outside_allowed(paths: list[str], allowed: list[str]) -> list[str]:
    pats = allowed or ["*"]
    return [p for p in paths if p.startswith(".git/") or not any(fnmatch.fnmatchcase(p, pat) for pat in pats)]


def _fail(msg: str, version: str | None, **kw) -> RunResult:
    return RunResult(False, None, msg[:2000], None, None, None, None, version, **kw)


def _sync_main(
    cfg: WorkerConfig, task: dict, wt: Path, env: dict[str, str], start: str, version: str, tick: Tick
) -> RunResult:
    """Merge the project's main into the task branch as the worker (no model run) and push: a
    fast-forward for the branch, so nothing is force-pushed and nothing is rewritten. A conflict
    is aborted and reported; the branch stays as it was.

    The worktree is one a model ran in before, so the same checks as before a dev commit/push run
    first (layout, repo config, gitdir links, HEAD on the branch, index rebuilt from HEAD)."""
    branch, default = task["branch"], task["project"]["default_branch"]
    upstream = f"refs/remotes/origin/{default}"
    repo = cfg.dev_root / task["project"]["name"] / "repo.git"
    try:
        verify_git_layout(repo, wt)
        check_repo_config(repo, wt)
        secure_gitdir(repo, wt)
        verify_head(wt, env, branch, start)
        reset_index(repo, wt, env)
    except (DevError, OSError) as e:
        return _fail(f"workspace check failed: {e}; nothing pushed", version, branch=branch)
    try:
        _git(["merge", "--no-edit", "--quiet", "-m", f"Merge {default} into {branch}", upstream], wt, env)
    except DevError as e:
        _git_rc(["merge", "--abort"], wt, env)
        return _fail(
            f"merging {default} into {branch} conflicts; nothing pushed ({e})", version, branch=branch
        )
    try:
        head = _git(["rev-parse", "HEAD"], wt, env).strip()
        base = _git(["merge-base", "HEAD", upstream], wt, env).strip()
        if head == start:
            return RunResult(
                True,
                f"{branch} already contains {default}; nothing pushed.",
                None,
                None,
                None,
                None,
                None,
                version,
                branch=branch,
                base_sha=base,
            )
        bad = outside_allowed(changed_paths(wt, base, env), task["project"].get("allowed_paths") or ["*"])
        if bad:
            return _fail("changes outside the allowed paths, nothing pushed: " + ", ".join(bad[:10]), version)
        _checkpoint(tick, "committed", head)
        if tick() is False:
            return runner_claude._lease_lost_result(version)
        verify_git_layout(repo, wt)
        check_repo_config(repo, wt)
        secure_gitdir(repo, wt)
        verify_head(wt, env, branch, start)
        remote = gateway_remote(cfg, repo, task["project"]["gateway_repo"], env)
        _git(["push", "--quiet", remote, f"HEAD:refs/heads/{branch}"], wt, env, timeout=900)
        _checkpoint(tick, "pushed", head)
    except (DevError, OSError) as e:
        return _fail(f"{e}; nothing reported as pushed", version, branch=branch)
    return RunResult(
        True,
        f"Merged {default} into {branch} at {head[:12]}; pushed for a new review.",
        None,
        None,
        None,
        None,
        None,
        version,
        branch=branch,
        base_sha=base,
        commit_sha=head,
    )


def run_dev_task(cfg: WorkerConfig, task: dict, agent_label: str, tick: Tick = lambda: True) -> RunResult:
    """A dev task (see the module docstring); the outcome carries the context provenance."""
    holder: dict = {}
    res = _run_dev_task(cfg, task, agent_label, tick, holder)
    if holder.get("context") is not None and res.context is None and not res.lease_lost:
        res.context = holder["context"].report()
    return res


def _run_dev_task(cfg: WorkerConfig, task: dict, agent_label: str, tick: Tick, holder: dict) -> RunResult:
    from agent_harbor.worker.context import build_context

    if not cfg.dev_enabled:
        return _fail("development tasks are disabled on this worker (HARBOR_DEV_ENABLED is not 1)", None)
    try:
        version = runner_claude.check_version(cfg)
    except VersionMismatch as e:
        return _fail(str(e), None)
    agent_id = task.get("agent_id") or ""
    branch = task.get("branch")
    try:
        write_git_config(cfg, agent_id)
        env = git_env(cfg)
        wt, base = prepare_worktree(cfg, task, env)
        repo = cfg.dev_root / task["project"]["name"] / "repo.git"
        task_tmp = prepare_task_tmp(cfg, task["project"]["name"], task["task_id"])
        start = _git(["rev-parse", "HEAD"], wt, env).strip()  # what the branch had before this run
    except (DevError, OSError) as e:
        return _fail(f"workspace setup failed: {e}", version, branch=branch)
    _checkpoint(tick, "worktree", f"{wt} base {base}")
    if tick() is False:
        return runner_claude._lease_lost_result(version)
    if task.get("sync_main"):
        return _sync_main(cfg, task, wt, env, start, version, tick)
    # project memory at the current main revision, read from the bare clone (never the worktree)
    ctx = build_context(task, budget_chars=cfg.context_budget_chars, repo=repo, env=env, resuming=False)
    holder["context"] = ctx
    brief = system_brief(task, agent_label) + "\n\n" + ctx.text
    code, out, err = runner_claude._invoke(
        cfg,
        build_command(cfg, task, wt, brief),
        wt,
        tick,
        env=model_env(cfg, task_tmp),
        timeout_s=cfg.dev_run_timeout_s,
        task=task,
    )
    if code == LEASE_LOST:
        return runner_claude._lease_lost_result(version)
    data = runner_claude._parse_output(out)
    if data is None:
        tail = (err or "").strip().splitlines()[-3:]
        return _fail(
            f"claude exited {code} without JSON output: {' | '.join(tail)}",
            version,
            branch=branch,
            base_sha=base,
        )
    common = dict(
        session_id=data.get("session_id"),
        cost_usd=data.get("total_cost_usd"),
        num_turns=data.get("num_turns"),
        duration_ms=data.get("duration_ms"),
        claude_version=version,
        raw=data,
        branch=branch,
        base_sha=base,
    )
    summary = data.get("result") if isinstance(data.get("result"), str) else ""
    if data.get("is_error") or code != 0:
        why = session_error("claude run", data, code, None)
        return RunResult(False, None, f"{why}; nothing pushed"[:2000], **common)
    _checkpoint(tick, "claude_done")
    try:
        # before the worker runs any git in a tree the model could write: same .git / gitdir, no
        # repo config that runs code (filters run on `add`, hooks on commit/push)
        verify_git_layout(repo, wt)
        check_repo_config(repo, wt)
        secure_gitdir(repo, wt)
        verify_head(wt, env, branch, base)
        reset_index(repo, wt, env)
        _git(["add", "-A"], wt, env)
        staged = _git_rc(["diff", "--cached", "--quiet"], wt, env)
        if staged != 0:
            first = task["prompt"].strip().splitlines()[0][:60] if task["prompt"].strip() else "changes"
            msg = (
                f"Task {int(task['task_id']):04d}: {first}\n\n"
                f"Agent: {agent_id}\nExecution: {task['execution_id']}:{task['fencing_token']}\n"
            )
            _git(["commit", "--quiet", "-m", msg], wt, env)
        verify_head(wt, env, branch, base)
        head = _git(["rev-parse", "HEAD"], wt, env).strip()
        if head in (base, start):
            _checkpoint(tick, "no_changes")
            text = (summary.strip() + "\n\n" if summary.strip() else "") + "No changes; nothing pushed."
            return RunResult(True, text, None, **common)
        bad = outside_allowed(changed_paths(wt, base, env), task["project"].get("allowed_paths") or ["*"])
        if bad:
            return RunResult(
                False,
                None,
                "changes outside the allowed paths, nothing pushed: " + ", ".join(bad[:10]),
                **common,
                commit_sha=head,
            )
        _checkpoint(tick, "committed", head)
        if tick() is False:  # never push for a lease we no longer hold
            return runner_claude._lease_lost_result(version)
        verify_git_layout(repo, wt)
        check_repo_config(repo, wt)
        secure_gitdir(repo, wt)
        verify_head(wt, env, branch, base)
        remote = gateway_remote(cfg, repo, task["project"]["gateway_repo"], env)
        # Idempotent side effect: pushing the same sha to the same branch again changes nothing.
        _git(["push", "--quiet", remote, f"HEAD:refs/heads/{branch}"], wt, env, timeout=900)
        _checkpoint(tick, "pushed", head)
    except DevError as e:
        return RunResult(False, None, f"{e}; nothing reported as pushed", **common)
    return RunResult(True, summary.strip() or "(no summary)", None, **common, commit_sha=head)
