"""The coordinator's only door to the merge gate: `harbor-merge` (gateway/harbor-merge).

Since 2026-10-26 (WP1) the coordinator runs as `miniowner` (a LaunchAgent) while harbor-merge
and the authoritative bare repos stay with unix user `harbor`. The coordinator reaches it through
one of three transports (`via`):
  ssh    `ssh -i <coordinator key> harbor@127.0.0.1 -- harbor-merge ...`; harbor's
         authorized_keys pins that key to `harbor-shell coordinator-merge`, which accepts only
         harbor-merge with the subcommands below and runs it as harbor (default).
  sudo   `sudo -n -u harbor <harbor-merge> ...` (the temporary night rule only).
  direct exec harbor-merge as the current user (tests; or a coordinator running as harbor).
In every case harbor-merge itself runs as harbor and does: opening change requests, recording the
reviewer's test run and review, recording the owner's approval, evaluating risk and merging, and
reading the project memory files (CONTEXT.md, DECISIONS.md) from main (`project-docs`).

This module is deliberately outside the coordinator package. CLAUDE.md Rule 1: the coordinator
never invokes Claude Code or any model. The coordinator-side packages (config, db, gateway,
coordinator) import no process primitive at all; this client is the single exception and it can
execute exactly one program, the configured harbor-merge (absolute path, basename
`harbor-merge`, a fixed set of subcommands, no shell, a minimal environment). Anything else is
refused before a process exists (tests/test_phase3_review_merge.py).

Every call returns the parsed JSON result or raises MergeDenied with harbor-merge's reason.
harbor-merge itself re-derives every identity from the gateway database; the names passed here
are only cross-checked by it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from collections.abc import Mapping
from pathlib import Path

DEFAULT_HARBOR_MERGE = Path("/Users/harbor/bin/harbor-merge")
SUBCOMMANDS = (
    "open-change",
    "record-review",
    "record-test",
    "record-approval",
    "record-owner-approval",
    "evaluate",
    "action-hash",
    "project-docs",
    "create-repo",
)
_ARG_RE = re.compile(r"[A-Za-z0-9._:/@+-]{1,200}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
# Only these HARBOR_* settings may be passed through (tests point them at temp dirs; on the mini
# harbor-merge uses its built-in /Users/harbor defaults). Never HARBOR_VIA_SSH or HARBOR_AGENT.
PASS_ENV = (
    "HARBOR_REPOS_DIR",
    "HARBOR_DATA_DIR",
    "HARBOR_LOG_DIR",
    "HARBOR_CONFIG_DIR",
    "HARBOR_NO_MIRROR",
    "HARBOR_REPO_READER",  # create-repo's ACL reader; tests only (default miniowner)
)
_NEW_REPO_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
TRANSPORTS = ("direct", "sudo", "ssh")
SSH = "/usr/bin/ssh"
SUDO = "/usr/bin/sudo"
_TARGET_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}@[A-Za-z0-9.:-]{1,253}")


class MergeDenied(Exception):
    """harbor-merge refused (exit 1) or could not be run; str(e) is its reason."""


class MergeUnavailable(MergeDenied):
    """harbor-merge could not be executed at all (missing, timeout): retry later."""


def action_hash(repo: str, branch: str, sha: str) -> str:
    """The same hash harbor-merge computes (`harbor-merge action-hash`): sha256 of
    repo NUL branch NUL sha. An approval is bound to it; any change of the action changes it."""
    return hashlib.sha256(f"{repo}\0{branch}\0{sha}".encode()).hexdigest()


class HarborMergeClient:
    def __init__(
        self,
        executable: Path | str = DEFAULT_HARBOR_MERGE,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 300.0,
        via: str = "direct",
        ssh_target: str = "harbor@127.0.0.1",
        ssh_key: Path | str | None = None,
        known_hosts: Path | str | None = None,
    ):
        exe = Path(executable)
        if not exe.is_absolute() or exe.name != "harbor-merge":
            raise ValueError("the merge gate must be an absolute path to harbor-merge")
        if via not in TRANSPORTS:
            raise ValueError(f"unknown harbor-merge transport {via!r}")
        self.executable = str(exe)
        self.via = via
        self.prefix: list[str] = []
        if via == "sudo":
            # -n: never prompt (fails closed when the rule is gone); -H: harbor's HOME
            self.prefix = [SUDO, "-n", "-H", "-u", "harbor"]
        elif via == "ssh":
            if not _TARGET_RE.fullmatch(ssh_target):
                raise ValueError("ssh target must be a plain user@host")
            if ssh_key is None or not Path(ssh_key).is_absolute():
                raise ValueError("the ssh transport needs an absolute key path")
            self.prefix = [
                SSH,
                "-F",
                "/dev/null",
                "-i",
                str(ssh_key),
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=4",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ClearAllForwardings=yes",
            ]
            if known_hosts is not None:
                self.prefix += ["-o", f"UserKnownHostsFile={known_hosts}"]
            self.prefix += ["-T", ssh_target, "--"]
        extra = dict(env or {})
        bad = [k for k in extra if k not in PASS_ENV]
        if bad:
            raise ValueError(f"environment not allowed for harbor-merge: {bad}")
        self.env = {
            "PATH": "/usr/bin:/bin",
            "HOME": os.environ.get("HOME", "/Users/harbor"),
            "LANG": "C.UTF-8",
            **extra,
        }
        self.timeout_s = timeout_s
        self.calls: list[list[str]] = []  # argv of every call (audit/tests)

    # ---- the only place a process is started --------------------------------------------------

    def _run(self, sub: str | None, *args: str) -> dict:
        """sub None = the merge itself (`harbor-merge <repo> <branch> <sha>`)."""
        if sub is not None and sub not in SUBCOMMANDS:
            raise MergeDenied(f"subcommand not allowed: {sub!r}")
        argv = [self.executable, *([sub] if sub else []), *args]
        self.calls.append(argv)
        if self.via == "ssh":
            # the remote side (harbor-shell coordinator-merge) shlex-splits this one string and
            # execs harbor-merge without a shell; every argument is quoted here
            argv = [*self.prefix, shlex.join(["harbor-merge", *argv[1:]])]
        elif self.via == "sudo":
            argv = [*self.prefix, *argv]
        try:
            proc = subprocess.run(
                argv,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise MergeUnavailable(f"harbor-merge could not run: {type(e).__name__}: {e}") from e
        if self.via == "ssh" and proc.returncode == 255:
            # ssh itself failed (door not installed, key refused, sshd down): not a gate decision
            raise MergeUnavailable(f"merge door unreachable: {(proc.stderr or '').strip()[-300:]}")
        if self.via == "sudo" and (proc.stderr or "").startswith("sudo:"):
            raise MergeUnavailable(f"sudo -u harbor refused: {proc.stderr.strip()[:300]}")
        if proc.returncode != 0:
            reason = (proc.stderr or proc.stdout).strip().splitlines()
            text = reason[-1] if reason else f"exit {proc.returncode}"
            raise MergeDenied(text.removeprefix("harbor-merge: denied: ")[:1000])
        out = proc.stdout.strip()
        if sub == "action-hash":
            return {"action_hash": out}
        try:
            data = json.loads(out)
        except ValueError as e:
            raise MergeDenied(f"harbor-merge printed no JSON: {out[:200]!r}") from e
        if not isinstance(data, dict):
            raise MergeDenied("harbor-merge printed unexpected JSON")
        return data

    def _merge_argv(self, repo: str, branch: str, sha: str) -> list[str]:
        for v in (repo, branch):
            if not _ARG_RE.fullmatch(v) or v.startswith("-"):
                raise MergeDenied(f"invalid argument {v!r}")
        if not _SHA_RE.fullmatch(sha):
            raise MergeDenied("sha must be 40 lowercase hex characters")
        return [repo, branch, sha]

    # ---- subcommands ---------------------------------------------------------------------------

    def open_change(self, repo: str, branch: str, task_id: int, author: str) -> dict:
        self._merge_argv(repo, branch, "0" * 40)
        if not _ARG_RE.fullmatch(author):
            raise MergeDenied("invalid author")
        return self._run("open-change", repo, branch, "--task-id", str(int(task_id)), "--author", author)

    def record_test(
        self,
        repo: str,
        branch: str,
        sha: str,
        passed: bool,
        command: str,
        agent: str,
        output_hash: str | None,
        counts: dict[str, int | None] | None = None,
    ) -> dict:
        args = [*self._merge_argv(repo, branch, sha), "pass" if passed else "fail", command[:500]]
        args += ["--agent", agent]
        for kind in ("passed", "failed", "skipped"):
            n = (counts or {}).get(kind)
            if n is not None:
                if not isinstance(n, int) or isinstance(n, bool) or n < 0:
                    raise MergeDenied(f"invalid {kind} count")
                args += [f"--{kind}-count", str(n)]
        if output_hash:
            if not _HEX64.fullmatch(output_hash):
                raise MergeDenied("output hash must be sha256 hex")
            args += ["--output-hash", output_hash]
        return self._run("record-test", *args)

    def record_review(
        self, repo: str, branch: str, sha: str, verdict: str, reviewer: str, findings: str
    ) -> dict:
        if verdict not in ("approve", "request_changes"):
            raise MergeDenied("invalid verdict")
        args = [*self._merge_argv(repo, branch, sha), verdict, "--reviewer", reviewer]
        return self._run("record-review", *args, "--findings", findings[:20000])

    def record_approval(self, repo: str, branch: str, sha: str, decided_by: str, ttl_seconds: int) -> dict:
        args = [*self._merge_argv(repo, branch, sha), decided_by, "--ttl-seconds", str(int(ttl_seconds))]
        return self._run("record-approval", *args)

    def record_owner_approval(
        self, repo: str, branch: str, sha: str, decided_by: str, ttl_seconds: int
    ) -> dict:
        """The owner approved exactly this sha WITHOUT an agent review (owner override). harbor-merge
        stores it apart from reviews (owner_approval, reason "owner override") and accepts it as
        the merge evidence for that one sha, once."""
        args = [*self._merge_argv(repo, branch, sha), decided_by, "--ttl-seconds", str(int(ttl_seconds))]
        return self._run("record-owner-approval", *args)

    def evaluate(self, repo: str, branch: str, sha: str, no_review: bool = False) -> dict:
        """no_review=True: every check except the evidence (what an owner override would merge)."""
        extra = ["--no-review"] if no_review else []
        return self._run("evaluate", *self._merge_argv(repo, branch, sha), *extra)

    def action_hash(self, repo: str, branch: str, sha: str) -> str:
        return self._run("action-hash", *self._merge_argv(repo, branch, sha))["action_hash"]

    def project_docs(self, repo: str) -> dict:
        """CONTEXT.md / DECISIONS.md as committed on the authoritative main of `repo` (read-only:
        `harbor-merge project-docs` runs git cat-file on the bare repo; no model involved)."""
        if not _ARG_RE.fullmatch(repo) or repo.startswith("-") or "/" in repo:
            raise MergeDenied(f"invalid argument {repo!r}")
        return self._run("project-docs", repo)

    def create_repo(self, repo: str, seed_branch: str | None = None, seed_sha: str | None = None) -> dict:
        """Folder projects (task 0039): create the authoritative bare repo (idempotent; harbor-merge
        installs the same hooks, permissions and reader ACLs as the existing repos). With a seed,
        main is created once from that worker branch at exactly that sha."""
        if not _NEW_REPO_RE.fullmatch(repo):
            raise MergeDenied(f"invalid new repo name {repo!r}")
        args = [repo]
        if (seed_branch is None) != (seed_sha is None):
            raise MergeDenied("seed branch and sha go together")
        if seed_branch is not None:
            self._merge_argv(repo, seed_branch, seed_sha)  # same checks as a merge
            args += ["--seed-branch", seed_branch, "--seed-sha", seed_sha]
        return self._run("create-repo", *args)

    @classmethod
    def from_config(cls, cfg) -> HarborMergeClient:
        """The client for a CoordinatorConfig (agent_harbor.config, WP1 block)."""
        return cls(
            cfg.harbor_merge_bin,
            via=cfg.harbor_merge_via,
            ssh_target=cfg.harbor_merge_ssh_target,
            ssh_key=cfg.merge_ssh_key,
            known_hosts=cfg.merge_known_hosts,
        )

    def merge(self, repo: str, branch: str, sha: str) -> dict:
        """`harbor-merge <repo> <branch> <sha>`: the gate checks everything again and pushes."""
        return self._run(None, *self._merge_argv(repo, branch, sha))
