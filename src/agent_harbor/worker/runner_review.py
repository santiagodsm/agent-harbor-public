"""Independent review of one exact commit (task kind `review`, Phase 3), behind policy.

For a leased review task the worker (never the author: the coordinator excludes it, this module
refuses too):

1. fetches the project from the authoritative gateway with its own key and checks out exactly
   the assigned sha, detached, in its own worktree `~/agent-workspaces/<project>/worktrees/review-<id>`;
2. measures the tests itself, in two steps (no OS sandbox since the night of 2026-10-26; a
   throwaway HOME and the per-task TMPDIR keep the run from touching the worker's dot-files):
   `uv sync --frozen` if the commit has a uv.lock, then the project's test command (from the
   project registry; default `uv run pytest -q`) with UV_OFFLINE=1, and hashes its output;
3. runs Claude Code `--model opus` with a `--json-schema` verdict (verdict approve/request_changes,
   tests_passed, findings, summary), with full access as the worker's user (runner_claude._invoke
   adds --dangerously-skip-permissions and the audit hook) except the edit tools, which are
   disallowed so the reviewer reviews exactly the assigned commit;
4. if the verdict is approve AND the worker's own test run passed, pushes
   `review/<id>-<slug>` at exactly that sha with its own key (the convention harbor-merge requires
   to derive the reviewer identity); otherwise pushes nothing;
5. reports verdict, findings, the test command, exit code and output hash, and whether the review
   branch was published.

"Tests passed" is the worker's measurement (exit code 0), never the model's claim. The model's
`tests_passed` is advisory and can only make the verdict stricter.
"""

from __future__ import annotations

import hashlib
import json
import re
import resource
import shlex
import subprocess
from pathlib import Path

from agent_harbor.claude_result import session_error
from agent_harbor.worker import runner_claude, runner_dev
from agent_harbor.worker.runner_claude import LEASE_LOST, RunResult, Tick, VersionMismatch
from agent_harbor.worker.runner_dev import (
    DevError,
    _checkpoint,
    _git,
    check_repo_config,
    expected_gitdir,
    secure_gitdir,
    verify_git_layout,
)
from agent_harbor.worker.settings import WorkerConfig

SHA_RE = re.compile(r"[0-9a-f]{40}")
SEVERITIES = ("blocker", "major", "minor", "nit")
VERDICT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "tests_passed", "findings", "summary"],
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "request_changes"]},
        "tests_passed": {"type": "boolean"},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "message"],
                "properties": {
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "message": {"type": "string"},
                },
            },
        },
    },
}
TEST_OUTPUT_TAIL = 6000
# The reviewer reviews one exact commit: it may read and run anything, but not edit.
REVIEW_DISALLOWED_TOOLS = ("Edit", "Write", "NotebookEdit")


def review_worktree_path(cfg: WorkerConfig, project: str, task_id: int) -> Path:
    return cfg.dev_root / project / "worktrees" / f"review-{int(task_id):04d}"


def review_branch_for(branch: str) -> str:
    """task/<id>-<slug> -> review/<id>-<slug> (computed here, never taken from the model)."""
    return "review/" + branch[len("task/") :]


def prepare_review_worktree(cfg: WorkerConfig, task: dict, env: dict[str, str]) -> tuple[Path, Path]:
    """A fresh detached worktree at exactly the assigned sha. Returns (worktree, bare repo).

    An earlier run of this review (a /retry) ran model-written tests in it, so the old worktree
    and its gitdir are deleted without following links and recreated, never reused."""
    project = task["project"]
    branch, sha = task["branch"], task["review"]["sha"]
    if not runner_dev.BRANCH_RE.fullmatch(branch or "") or not SHA_RE.fullmatch(sha or ""):
        raise DevError("invalid branch or sha")
    repo = runner_dev.ensure_clone(cfg, project, env)
    # the exact commit must be on the gateway (the branch may have moved on: then this review is
    # stale, but the sha still exists and the coordinator decides; it never merges a moved branch)
    if _git(["cat-file", "-t", sha], repo, env).strip() != "commit":
        raise DevError(f"{sha[:12]} is not a commit on the gateway")
    wt = review_worktree_path(cfg, project["name"], task["task_id"])
    check_repo_config(repo, wt)
    runner_dev.remove_tree_nofollow(wt)
    runner_dev.remove_tree_nofollow(expected_gitdir(repo, wt))
    _git(["worktree", "prune"], repo, env)
    wt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if wt.parent.is_symlink() or not wt.parent.is_dir():
        raise DevError(f"{wt.parent} is not a plain directory; refusing")
    _git(["worktree", "add", "--quiet", "--detach", str(wt), sha], repo, env)
    verify_git_layout(repo, wt)
    if _git(["rev-parse", "HEAD"], wt, env).strip() != sha:
        raise DevError("review worktree is not at the assigned sha")
    return wt, repo


DEPS_COMMAND = ("uv", "sync", "--frozen")


NOFILE_TARGET = 8192


def _raise_nofile_limit() -> None:
    """launchd starts the worker with a soft open-files limit of 256, which a real suite (this
    repo's included) exhausts; children inherit the soft limit, so raise it (never above hard)."""
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = NOFILE_TARGET if hard == resource.RLIM_INFINITY else min(NOFILE_TARGET, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (OSError, ValueError):
        pass


def _run_step(cfg: WorkerConfig, argv: list[str], wt: Path, env: dict[str, str]) -> tuple[int, str]:
    _raise_nofile_limit()
    try:
        proc = subprocess.run(
            argv,
            cwd=wt,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=cfg.test_timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        out = e.stdout if isinstance(e.stdout, str) else (e.stdout or b"").decode(errors="replace")
        return 124, (out or "") + f"\ntimed out after {cfg.test_timeout_s}s"
    except OSError as e:
        return 127, f"cannot run {argv[0]}: {e}"
    return proc.returncode, proc.stdout or ""


def review_env(cfg: WorkerConfig, task_tmp: Path) -> dict[str, str]:
    """The model env plus a throwaway HOME inside the task TMPDIR: code under test that looks in
    `~` (git's ~/.gitconfig, tools' dot-dirs) finds an empty home it may write to, never the
    worker's. uv still finds its managed Pythons in the real ~/.local/share/uv (read-only)."""
    env = runner_dev.model_env(cfg, task_tmp)
    fake_home = task_tmp / "home"
    fake_home.mkdir(mode=0o700, exist_ok=True)
    if fake_home.is_symlink() or not fake_home.is_dir():
        raise DevError(f"{fake_home} is not a plain directory; refusing")
    env["UV_PYTHON_INSTALL_DIR"] = str(Path.home() / ".local" / "share" / "uv" / "python")
    env["HOME"] = str(fake_home)
    env["TMPPREFIX"] = str(task_tmp / "zsh")  # zsh here-documents (default /tmp/zsh: not writable)
    return env


def install_deps(cfg: WorkerConfig, wt: Path, task_tmp: Path) -> tuple[int, str] | None:
    """Step 1 of the review test run: if the reviewed commit has a `uv.lock`, install exactly the
    locked dependencies (`uv sync --frozen`: no re-resolution, hash-checked).
    Returns None when there is nothing to install (no uv.lock), else (exit code, output)."""
    lock = wt / "uv.lock"
    if lock.is_symlink() or not lock.is_file():
        return None
    env = review_env(cfg, task_tmp)
    env.pop("UV_OFFLINE", None)
    return _run_step(cfg, list(DEPS_COMMAND), wt, env)


def run_tests(cfg: WorkerConfig, command: str, wt: Path, tick: Tick, task_tmp: Path) -> tuple[int, str]:
    """Step 2: the project's test command in the review worktree: no shell, no tokens, and
    `UV_OFFLINE=1`, so `uv run` uses what step 1 installed and never fetches.
    Returns (exit code, combined output)."""
    try:
        argv = shlex.split(command)
    except ValueError as e:
        return 127, f"invalid test command: {e}"
    if not argv:
        return 127, "empty test command"
    env = review_env(cfg, task_tmp)
    env["UV_OFFLINE"] = "1"
    return _run_step(cfg, argv, wt, env)


def measured_test_run(
    cfg: WorkerConfig, test_cmd: str, wt: Path, task_tmp: Path, tick: Tick
) -> tuple[int, str] | None:
    """The review worker's own measurement, in two steps: `uv sync --frozen` (only if the commit
    has a uv.lock), then the test command offline. Returns (exit code, output), or None if the
    lease was lost in between. A failed install is a failed test run (its exit code), and the
    tests are not started."""
    deps = install_deps(cfg, wt, task_tmp)
    if deps is not None:
        _checkpoint(tick, "deps", f"{' '.join(DEPS_COMMAND)} exit {deps[0]}")
        if tick() is False:
            return None
        if deps[0] != 0:
            head = f"dependency install `{' '.join(DEPS_COMMAND)}` failed (exit {deps[0]}); tests not run\n"
            return deps[0], head + deps[1]
    return run_tests(cfg, test_cmd, wt, tick, task_tmp)


_COUNT_RE = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|deselected)\b")
_SUMMARY_RE = re.compile(r"^=*\s*(?:\d+ [a-z]+(?:, )?)+.* in \d+(?:\.\d+)?s\b")


def parse_test_counts(output: str) -> dict[str, int] | None:
    """Passed/failed/skipped counts from the pytest summary line (the last line like
    `1 failed, 370 passed, 31 skipped, 2 deselected in 284.1s`), or None if there is none.
    The counts are evidence for humans (skips hide what was not run); the exit code stays the
    source of truth for pass/fail and an unparseable summary never changes it."""
    for line in reversed((output or "").splitlines()[-200:]):
        line = line.strip()
        if not _SUMMARY_RE.match(line):
            continue
        found = dict.fromkeys(("passed", "failed", "skipped", "error"), 0)
        for n, kind in _COUNT_RE.findall(line.split(" in ")[0]):
            kind = "error" if kind.startswith("error") else kind
            if kind in found:
                found[kind] += int(n)
        return {
            "passed": found["passed"],
            "failed": found["failed"] + found["error"],
            "skipped": found["skipped"],
        }
    return None


def system_brief(task: dict, agent_label: str, tests_ok: bool, exit_code: int) -> str:
    rv = task["review"]
    cmd = task["project"]["test_command"]
    return (
        f"You are the {agent_label} in Owner's Agent Harbor, the INDEPENDENT REVIEWER of a change by "
        f"{rv.get('author_agent')} on project {task['project']['name']}. Your working directory is a "
        f"checkout of exactly commit {rv['sha']} (branch {task['branch']}). Review the diff "
        f"against {task['project']['default_branch']} for correctness, requirements, test coverage, "
        "security and unintended effects. Do not edit files, commit or push (the edit tools are off; "
        "every tool call is audited). You may run commands, e.g. the test command "
        f"`{cmd}`. The worker already ran it: exit code {exit_code} "
        f"({'passed' if tests_ok else 'FAILED'}). Approve only if the change is correct "
        "and safe and the tests pass; otherwise request changes with concrete findings the author can "
        "act on. Answer with the JSON verdict only."
    )


def build_prompt(task: dict, diffstat: str, test_tail: str) -> str:
    rv = task["review"]
    return (
        f"Review commit {rv['sha']} on branch {task['branch']} (round {rv.get('round', 1)}).\n"
        f"Task: {task['prompt'][:2000]}\n\n"
        f"Changed files against {task['project']['default_branch']}:\n{diffstat[:4000]}\n\n"
        f"Test output (tail):\n{test_tail[-TEST_OUTPUT_TAIL:]}"
    )


def build_command(cfg: WorkerConfig, task: dict, wt: Path, prompt: str, brief: str) -> list[str]:
    """The review run's own flags; runner_claude._invoke adds --dangerously-skip-permissions, the
    audit hook, the catalog's MCP servers and skills, and DISABLE_AUTOUPDATER=1."""
    safe_prompt = " " + prompt if prompt.startswith("-") else prompt
    cmd = [
        cfg.claude_bin,
        "-p",
        safe_prompt,
        "--output-format",
        "json",
        "--model",
        cfg.review_model,
        "--json-schema",
        json.dumps(VERDICT_SCHEMA, sort_keys=True),
        "--disallowedTools",
        ",".join(REVIEW_DISALLOWED_TOOLS),
        "--append-system-prompt",
        brief,
    ]
    return cmd  # task 0143b: no turn or dollar limit; review_run_timeout_s stays


def parse_verdict(data: dict) -> dict | None:
    """The structured verdict from Claude Code's JSON result (`structured_output`, or a JSON
    `result` string), validated against VERDICT_SCHEMA's shape. None if unusable."""
    v = data.get("structured_output")
    if not isinstance(v, dict) and isinstance(data.get("result"), str):
        try:
            v = json.loads(data["result"])
        except ValueError:
            v = None
    if not isinstance(v, dict):
        return None
    if v.get("verdict") not in ("approve", "request_changes") or not isinstance(v.get("tests_passed"), bool):
        return None
    findings = []
    for f in v.get("findings") or []:
        if not isinstance(f, dict) or not isinstance(f.get("message"), str):
            continue
        item = {
            "severity": f.get("severity") if f.get("severity") in SEVERITIES else "minor",
            "message": f["message"][:4000],
        }
        if isinstance(f.get("file"), str):
            item["file"] = f["file"][:500]
        if isinstance(f.get("line"), int):
            item["line"] = f["line"]
        findings.append(item)
    return {
        "verdict": v["verdict"],
        "tests_passed": v["tests_passed"],
        "findings": findings[:100],
        "summary": (v.get("summary") if isinstance(v.get("summary"), str) else "")[:20000],
    }


def incomplete_review(data: dict, verdict: dict | None) -> str | None:
    """Why this review cannot count as an approval although the run itself succeeded: no valid
    verdict (an empty review), an approval with nothing in it, or tool calls the permission
    layer denied (the reviewer could not look at what it meant to). None = the review is usable."""
    denials = data.get("permission_denials")
    if isinstance(denials, list) and denials:
        tools = []
        for d in denials[:5]:
            if isinstance(d, dict):
                name = str(d.get("tool_name") or "?")[:40]
                inp = d.get("tool_input") if isinstance(d.get("tool_input"), dict) else {}
                what = str(inp.get("command") or inp.get("file_path") or inp.get("pattern") or "")[:120]
                tools.append(f"{name}" + (f" `{what}`" if what else ""))
        return (
            f"the review is incomplete: {len(denials)} of the reviewer's tool call(s) were denied "
            f"({'; '.join(tools) or 'unknown tools'}); re-run the review"
        )
    if verdict is None:
        return "the review is empty: the reviewer returned no valid JSON verdict"
    if verdict["verdict"] == "approve" and not verdict["summary"].strip() and not verdict["findings"]:
        return "the review is empty: the reviewer approved without any summary or findings"
    return None


def _fail(msg: str, version: str | None) -> RunResult:
    return RunResult(False, None, msg[:2000], None, None, None, None, version)


def run_review_task(cfg: WorkerConfig, task: dict, agent_label: str, tick: Tick = lambda: True) -> RunResult:
    if not cfg.review_enabled:
        return _fail("review tasks are disabled on this worker (HARBOR_REVIEW_ENABLED is not 1)", None)
    rv = task.get("review") or {}
    agent_id = task.get("agent_id") or ""
    if not rv or rv.get("author_agent") == agent_id:
        return _fail("refusing to review: this worker is the author (or no review assignment)", None)
    try:
        version = runner_claude.check_version(cfg)
    except VersionMismatch as e:
        return _fail(str(e), None)
    sha, branch = rv.get("sha") or "", task.get("branch") or ""
    test_cmd = (task.get("project") or {}).get("test_command") or "uv run pytest -q"
    task["project"]["test_command"] = test_cmd
    try:
        runner_dev.write_git_config(cfg, agent_id)
        env = runner_dev.git_env(cfg)
        wt, repo = prepare_review_worktree(cfg, task, env)
        name = task["project"]["name"]
        task_tmp = runner_dev.prepare_task_tmp(cfg, name, task["task_id"])
        default = task["project"]["default_branch"]
        # diff in the bare repo, before any model-written code has run in the worktree
        diffstat = _git(["diff", "--stat", f"refs/remotes/origin/{default}...{sha}"], repo, env)
    except (DevError, OSError) as e:
        return _fail(f"review workspace setup failed: {e}", version)
    _checkpoint(tick, "review_worktree", f"{wt} at {sha}")
    if tick() is False:
        return runner_claude._lease_lost_result(version)
    measured = measured_test_run(cfg, test_cmd, wt, task_tmp, tick)
    if measured is None:
        return runner_claude._lease_lost_result(version)
    code, output = measured
    tests_ok = code == 0  # the exit code decides; the parsed counts are only evidence
    counts = parse_test_counts(output) or {}
    out_hash = hashlib.sha256(output.encode("utf-8", errors="replace")).hexdigest()
    _checkpoint(tick, "tests", f"exit {code} sha256 {out_hash[:16]}")
    if tick() is False:
        return runner_claude._lease_lost_result(version)
    brief = system_brief(task, agent_label, tests_ok, code)
    rc, out, err = runner_claude._invoke(
        cfg,
        build_command(cfg, task, wt, build_prompt(task, diffstat, output), brief),
        wt,
        tick,
        env=runner_dev.model_env(cfg, task_tmp),
        timeout_s=cfg.review_run_timeout_s,
        task=task,
    )
    if rc == LEASE_LOST:
        return runner_claude._lease_lost_result(version)
    data = runner_claude._parse_output(out)
    if data is None or data.get("is_error") or rc != 0:
        return _fail(f"{session_error('review run', data, rc, err)}; no verdict, nothing pushed", version)
    verdict = parse_verdict(data)
    common = dict(
        session_id=data.get("session_id"),
        cost_usd=data.get("total_cost_usd"),
        num_turns=data.get("num_turns"),
        duration_ms=data.get("duration_ms"),
        claude_version=version,
        raw=data,
    )
    problem = incomplete_review(data, verdict)
    if problem is not None:
        # safe default, stated: not an approval, nothing pushed, the reason goes to the author
        verdict = {
            "verdict": "request_changes",
            "tests_passed": bool(verdict and verdict["tests_passed"]),
            "findings": [
                {"severity": "blocker", "message": problem},
                *((verdict or {}).get("findings") or []),
            ][:100],
            "summary": f"Not approved: {problem}.",
        }
    _checkpoint(tick, "verdict", verdict["verdict"])
    rbranch = review_branch_for(branch)
    approve = verdict["verdict"] == "approve" and tests_ok and verdict["tests_passed"]
    pushed = False
    if approve:
        if tick() is False:  # never publish a verdict for a lease we no longer hold
            return runner_claude._lease_lost_result(version)
        try:
            # Pushed from the bare repo (never from the worktree, where model-written code ran),
            # after the same config checks as a dev push, to the checked gateway URL. The review
            # branch is this reviewer's own verdict pointer (owned by its key at the gateway); it
            # may move to a later sha of the same change, hence '+'.
            check_repo_config(repo, wt)
            secure_gitdir(repo, wt)
            remote = runner_dev.gateway_remote(cfg, repo, task["project"]["gateway_repo"], env)
            if _git(["cat-file", "-t", sha], repo, env).strip() != "commit":
                raise DevError(f"{sha[:12]} is not a commit")
            _git(["push", "--quiet", remote, f"+{sha}:refs/heads/{rbranch}"], repo, env, timeout=900)
        except (DevError, OSError) as e:
            return RunResult(False, None, f"approved, but publishing {rbranch} failed: {e}", **common)
        pushed = True
        _checkpoint(tick, "review_pushed", f"{rbranch} {sha}")
    report = {
        "sha": sha,
        "branch": branch,
        "verdict": "approve" if approve else "request_changes",
        "tests_passed": tests_ok,
        "findings": verdict["findings"],
        "summary": verdict["summary"],
        "test_command": test_cmd,
        "test_exit_code": code,
        "test_output_hash": out_hash,
        "test_passed_count": counts.get("passed"),
        "test_failed_count": counts.get("failed"),
        "test_skipped_count": counts.get("skipped"),
        "review_branch": rbranch,
        "review_branch_pushed": pushed,
    }
    if verdict["verdict"] == "approve" and not approve:
        report["findings"] = [
            {"severity": "blocker", "message": f"`{test_cmd}` failed (exit {code}): {output[-500:]}"},
            *report["findings"],
        ][:100]
    text = verdict["summary"] or f"{report['verdict']} ({len(report['findings'])} findings)"
    return RunResult(True, text, None, **common, branch=branch, review=report)
