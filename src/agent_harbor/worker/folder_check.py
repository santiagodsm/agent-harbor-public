"""Folder projects (task 0039): the worker side of making a /projects folder codable.

The coordinator never touches the folder. It leases this worker a task whose lease carries
`onboard` = {onboard_id, phase, path, repo, branch, main_sha?}:

- phase "check": read-only. The folder must be a plain git repo at its own top level, on branch
  main, clean (no changes, no untracked files, nothing in progress), not shallow, without
  repo-local git config that could run code, and every blob reachable from main must pass
  `agent_harbor.secret_scan`'s patterns (the whole history is pushed, not only the tip). It also
  detects a test command for reviews. Nothing is written.
- phase "publish": the same checks again (main must still be the sha the owner confirmed), then
  push main to the new harbor repo as `task/onboard-<id>` with this worker's gateway key, and make
  the folder a working clone of it: `origin` = the gateway (an existing other origin is kept as
  `pre-harbor-origin`), main tracks origin/main. The coordinator then creates main on the bare
  repo from that branch (`harbor-merge create-repo --seed-*`).

Any problem stops onboarding with a plain reason and leaves the folder untouched (the publish
phase writes only after every check passed). Night 1 covers Mac mini folders under
HomeData/Projects only; MacBook folders are deferred (NIGHT_PLAN Q4), so a root that is not on
HomeData is refused here too.

HomeData never blocks: the whole job runs in a homedata_io thread with a hard deadline (each git
call has its own timeout as well); the volume UUID guard runs first; the worker keeps its lease
alive while it waits and stops waiting once the lease is lost.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from agent_harbor import homedata_io
from agent_harbor.config import HOMEDATA_MOUNT
from agent_harbor.secret_scan import SKIP_SUFFIXES, scan_text
from agent_harbor.volume_guard import require_volume
from agent_harbor.worker import runner_dev
from agent_harbor.worker.project_workdir import WorkdirRefused, _resolve_workdir
from agent_harbor.worker.runner_claude import RunResult, Tick
from agent_harbor.worker.settings import WorkerConfig

REPO_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")  # = harbor-merge CREATE_NAME_RE
ONBOARD_BRANCH_RE = re.compile(r"task/onboard-[0-9]{1,9}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
PREVIOUS_ORIGIN = "pre-harbor-origin"
JOB_TIMEOUT_S = 840.0  # whole job (secret scan of the history + push); under the 900 s lease
GIT_TIMEOUT_S = 120
PUSH_TIMEOUT_S = 600
MAX_SCAN_BLOB = 20_000_000  # bytes; larger blobs are listed as not scanned (data files)
# Database files are never onboarded (review fix 8): their content is binary (not scanned) and
# typically holds personal data or tokens. Any such blob in main's history refuses the folder.
DB_SUFFIXES = (".sqlite", ".sqlite3", ".db", ".db3", ".sqlite-wal", ".sqlite-shm", ".db-wal", ".db-shm")
IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply")


class Refused(RuntimeError):
    """Onboarding stops; str(e) is the plain reason shown to the owner."""


# ---- git in the folder ----------------------------------------------------------------------------


def _git(path: Path, args: list[str], env: dict[str, str], timeout: float = GIT_TIMEOUT_S, ok=(0,)):
    """git with the worker's safe flags (no hooks, no fsmonitor, no credential helper) and its
    isolated config (GIT_CONFIG_GLOBAL = worker config, no system config)."""
    try:
        proc = subprocess.run(
            # --no-optional-locks: the check never rewrites the folder's index (git status would)
            ["git", *runner_dev.GIT_SAFE_ARGS, "--no-optional-locks", "-C", str(path), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise Refused(f"git {args[0]} did not finish within {timeout:g} s") from None
    except OSError as e:
        raise Refused(f"git {args[0]} could not run: {e}") from None
    if proc.returncode not in ok:
        tail = " | ".join((proc.stderr or proc.stdout).strip().splitlines()[-2:])
        raise Refused(f"git {args[0]} failed (exit {proc.returncode}): {tail}"[:500])
    return proc


def _out(path: Path, args: list[str], env: dict[str, str], **kw) -> str:
    return _git(path, args, env, **kw).stdout.strip()


# ---- checks ---------------------------------------------------------------------------------------


def _resolve(cfg: WorkerConfig, raw_path: str, volume_check, homedata_only: bool = True) -> Path:
    """The folder, accepted only directly under a projects root on HomeData (mini folders only),
    after the HomeData volume UUID check (project_workdir's rules: never an internal substitute).
    homedata_only=False exists for tests (temp dirs)."""
    raw = Path(raw_path)
    root = raw.parent
    on_homedata = root == HOMEDATA_MOUNT or HOMEDATA_MOUNT in root.parents
    if not on_homedata and homedata_only:
        raise Refused("only Mac mini folders under HomeData/Projects can be made codable for now")
    try:
        return _resolve_workdir(cfg, {"workdir": {"path": raw_path}}, volume_check)
    except WorkdirRefused as e:
        raise Refused(str(e)) from None


def _check_git_dir(path: Path) -> Path:
    gitdir = path / ".git"
    if gitdir.is_symlink() or not gitdir.is_dir():
        raise Refused("the folder is not a git repository with its own .git directory")
    if (gitdir / "shallow").exists():
        raise Refused("the folder is a shallow clone; its full history is needed")
    for name in IN_PROGRESS:
        if (gitdir / name).exists():
            raise Refused(f"a git operation is in progress in the folder ({name}); finish or abort it")
    cfg_file = gitdir / "config"
    if cfg_file.is_symlink():
        raise Refused(".git/config is a symlink")
    try:
        bad = (
            runner_dev.forbidden_config_keys(runner_dev._config_names(cfg_file)) if cfg_file.exists() else []
        )
    except runner_dev.DevError as e:
        raise Refused(str(e)) from None
    if bad:
        raise Refused(
            "the folder's .git/config sets keys that could run code or redirect git: "
            + ", ".join(sorted(set(bad))[:8])
        )
    return gitdir


def _dirty(path: Path, env: dict[str, str]) -> list[str]:
    raw = _out(path, ["status", "--porcelain=v1", "-z", "--untracked-files=normal"], env)
    entries = [e for e in raw.split("\0") if e]
    return [e[3:] if len(e) > 3 else e for e in entries]


def _scan_history(path: Path, env: dict[str, str], deadline: float) -> tuple[list[str], int, list[str]]:
    """(findings as "path: kind", blobs scanned, files not scanned as "path (why)") over every blob
    reachable from main. Never returns or logs a matched value. Refuses a history that contains a
    database file."""
    listing = _out(path, ["rev-list", "--objects", "refs/heads/main"], env, timeout=GIT_TIMEOUT_S * 3)
    names: dict[str, str] = {}
    for line in listing.splitlines():
        sha, _, name = line.partition(" ")
        if name and SHA_RE.fullmatch(sha):
            names.setdefault(sha, name)
    if not names:
        return [], 0, []
    dbs = sorted({n for n in names.values() if n.lower().endswith(DB_SUFFIXES)})
    if dbs:
        shown = ", ".join(dbs[:5]) + (f" and {len(dbs) - 5} more" if len(dbs) > 5 else "")
        raise Refused(
            f"the folder's history contains database files ({shown}); they cannot be scanned for "
            "secrets and are never onboarded. Remove them from the history (or start a clean repo) first"
        )
    with tempfile.TemporaryFile("w+") as fh:
        fh.write("\n".join(names) + "\n")
        fh.seek(0)
        proc = subprocess.run(
            [
                "git",
                *runner_dev.GIT_SAFE_ARGS,
                "-C",
                str(path),
                "cat-file",
                "--batch-check=%(objectname) %(objecttype) %(objectsize)",
            ],
            env=env,
            stdin=fh,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S * 3,
            check=False,
        )
    if proc.returncode != 0:
        raise Refused("git cat-file failed while listing the history")
    wanted, skipped = [], []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[1] != "blob":
            continue
        sha, size = parts[0], int(parts[2])
        name = names.get(sha, "?")
        if Path(name).suffix in SKIP_SUFFIXES:
            skipped.append(f"{name} (binary)")
            continue
        if size > MAX_SCAN_BLOB:
            skipped.append(f"{name} (over 20 MB)")
            continue
        wanted.append(sha)
    findings: list[str] = []
    scanned = 0
    if not wanted:
        return findings, scanned, skipped
    with tempfile.TemporaryFile("w+") as fh:
        fh.write("\n".join(wanted) + "\n")
        fh.seek(0)
        p = subprocess.Popen(
            ["git", *runner_dev.GIT_SAFE_ARGS, "-C", str(path), "cat-file", "--batch"],
            env=env,
            stdin=fh,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            out = p.stdout
            assert out is not None
            while True:
                if time.monotonic() > deadline:
                    raise Refused("the secret scan of the folder's history took too long")
                header = out.readline()
                if not header:
                    break
                sha, _typ, size_s = header.decode().split()
                data = out.read(int(size_s))
                out.read(1)  # the newline after each object
                scanned += 1
                if b"\x00" in data[:4096]:
                    skipped.append(f"{names.get(sha, sha)} (binary)")
                    continue
                for kind in scan_text(data.decode("utf-8", errors="replace")):
                    findings.append(f"{names.get(sha, sha)}: {kind}")
        finally:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)
    return findings, scanned, skipped


def _read_committed(path: Path, env: dict[str, str], name: str) -> str | None:
    proc = _git(path, ["cat-file", "-p", f"refs/heads/main:{name}"], env, ok=(0, 128))
    if proc.returncode != 0 or len(proc.stdout) > 1_000_000:
        return None
    return proc.stdout


def detect_test_command(path: Path, env: dict[str, str]) -> str | None:
    """A test command for reviews, from files committed on main (never from model text):
    pyproject.toml that mentions pytest -> uv run pytest -q; package.json with a test script ->
    npm test; a Makefile with a test target -> make test."""
    py = _read_committed(path, env, "pyproject.toml")
    if py is not None and "pytest" in py:
        return "uv run pytest -q"
    pkg = _read_committed(path, env, "package.json")
    if pkg is not None:
        try:
            scripts = json.loads(pkg).get("scripts") or {}
        except (ValueError, AttributeError):
            scripts = {}
        if isinstance(scripts, dict) and isinstance(scripts.get("test"), str):
            if "no test specified" not in scripts["test"]:
                return "npm test"
    mk = _read_committed(path, env, "Makefile")
    if mk is not None and re.search(r"(?m)^test\s*:", mk):
        return "make test"
    return None


def inspect_folder(path: Path, env: dict[str, str], deadline: float) -> dict:
    """Every check (blocking; runs inside the homedata_io thread). Raises Refused."""
    _check_git_dir(path)
    top = _out(path, ["rev-parse", "--show-toplevel"], env)
    if Path(top).resolve() != path.resolve():
        raise Refused(f"the folder is inside another git repository ({top})")
    if _out(path, ["rev-parse", "--is-bare-repository"], env) != "false":
        raise Refused("the folder is a bare repository")
    head = _git(path, ["symbolic-ref", "-q", "HEAD"], env, ok=(0, 1)).stdout.strip()
    main = _git(
        path, ["rev-parse", "--verify", "-q", "refs/heads/main^{commit}"], env, ok=(0, 1)
    ).stdout.strip()
    if not SHA_RE.fullmatch(main):
        raise Refused("the folder has no main branch; create or rename one to main first")
    if head != "refs/heads/main":
        raise Refused(f"the folder is on {head or 'a detached HEAD'}, not main; check out main first")
    dirty = _dirty(path, env)
    if dirty:
        shown = ", ".join(dirty[:5]) + (f" and {len(dirty) - 5} more" if len(dirty) > 5 else "")
        raise Refused(
            f"the folder has uncommitted changes or untracked files ({shown}); commit or remove them"
        )
    findings, scanned, skipped = _scan_history(path, env, deadline)
    if findings:
        shown = "; ".join(findings[:5]) + (f" and {len(findings) - 5} more" if len(findings) > 5 else "")
        raise Refused(f"the secret scan found possible secrets in the history: {shown}")
    origin = _git(path, ["config", "--get", "remote.origin.url"], env, ok=(0, 1)).stdout.strip()
    return {
        "main_sha": main,
        "commits": int(_out(path, ["rev-list", "--count", "refs/heads/main"], env) or 0),
        "files": len(
            [
                x
                for x in _out(path, ["ls-tree", "-r", "-z", "--name-only", "refs/heads/main"], env).split(
                    "\0"
                )
                if x
            ]
        ),
        "blobs_scanned": scanned,
        "not_scanned": sorted(set(skipped))[:10],
        "not_scanned_count": len(set(skipped)),
        "test_command": detect_test_command(path, env),
        "origin": origin or None,
    }


def publish(cfg: WorkerConfig, path: Path, env: dict[str, str], repo: str, branch: str, sha: str) -> dict:
    """Push main as the onboarding branch, then point the folder at the gateway (blocking)."""
    url_candidates = {f"{h}:{repo}" for h in cfg.gateway_candidates()}
    try:
        host = runner_dev.select_gateway_host(cfg, repo, env, path)
    except runner_dev.DevError as e:
        raise Refused(f"the gateway did not answer for {repo}: {e}") from None
    url = f"{host}:{repo}"
    _git(path, ["push", "--quiet", url, f"{sha}:refs/heads/{branch}"], env, timeout=PUSH_TIMEOUT_S)
    previous = _git(path, ["config", "--get", "remote.origin.url"], env, ok=(0, 1)).stdout.strip()
    kept = None
    if not previous:
        _git(path, ["remote", "add", "origin", url], env)
    elif previous in url_candidates:
        _git(path, ["remote", "set-url", "origin", url], env)  # already onboarded (re-run)
    else:
        exists = _git(
            path, ["config", "--get", f"remote.{PREVIOUS_ORIGIN}.url"], env, ok=(0, 1)
        ).stdout.strip()
        if exists:
            raise Refused(f"the folder already has a remote named {PREVIOUS_ORIGIN}; remove or rename it")
        _git(path, ["remote", "rename", "origin", PREVIOUS_ORIGIN], env)
        _git(path, ["remote", "add", "origin", url], env)
        kept = previous
    _git(path, ["config", "branch.main.remote", "origin"], env)
    _git(path, ["config", "branch.main.merge", "refs/heads/main"], env)
    return {"pushed_branch": branch, "origin": url, "previous_origin": kept}


# ---- the task -------------------------------------------------------------------------------------


def _job(
    cfg: WorkerConfig, ob: dict, env: dict[str, str], volume_check, deadline: float, homedata_only: bool
) -> dict:
    path = _resolve(cfg, str(ob.get("path") or ""), volume_check, homedata_only)
    report = inspect_folder(path, env, deadline)
    if ob["phase"] == "check":
        return report
    if report["main_sha"] != ob.get("main_sha"):
        raise Refused(
            f"main moved since the check (was {str(ob.get('main_sha'))[:12]}, "
            f"now {report['main_sha'][:12]}); send /codable again"
        )
    report.update(publish(cfg, path, env, ob["repo"], ob["branch"], report["main_sha"]))
    return report


def _validate(ob) -> dict:
    if not isinstance(ob, dict) or ob.get("phase") not in ("check", "publish"):
        raise Refused("invalid onboarding lease")
    if not REPO_RE.fullmatch(str(ob.get("repo") or "")):
        raise Refused("invalid repo name in the onboarding lease")
    if not ONBOARD_BRANCH_RE.fullmatch(str(ob.get("branch") or "")):
        raise Refused("invalid onboarding branch in the lease")
    if ob["phase"] == "publish" and not SHA_RE.fullmatch(str(ob.get("main_sha") or "")):
        raise Refused("the publish step needs the checked main sha")
    return ob


def run_onboard_task(
    cfg: WorkerConfig,
    task: dict,
    agent_label: str,
    tick: Tick = lambda: True,
    volume_check=require_volume,
    homedata_only: bool = True,
) -> RunResult:
    """Run one onboarding phase. A refusal is a failed task whose error is the plain reason."""
    start = time.monotonic()

    def result(ok: bool, payload: dict | None, error: str | None, lease_lost: bool = False) -> RunResult:
        return RunResult(
            ok=ok,
            result=json.dumps({"onboard": payload}, sort_keys=True) if payload is not None else None,
            error=error,
            session_id=None,
            cost_usd=None,
            num_turns=None,
            duration_ms=int((time.monotonic() - start) * 1000),
            claude_version=None,
            lease_lost=lease_lost,
            branch=(payload or {}).get("pushed_branch"),
            commit_sha=(payload or {}).get("main_sha"),
            model="none",
        )

    try:
        ob = _validate(task.get("onboard"))
        runner_dev.write_git_config(cfg, str(task.get("agent_id") or "worker"))
        env = runner_dev.git_env(cfg)
        deadline = start + JOB_TIMEOUT_S
        fut = homedata_io.submit(_job, cfg, ob, env, volume_check, deadline, homedata_only)
    except Refused as e:
        return result(False, None, str(e))
    except (homedata_io.DriveNotResponding, runner_dev.DevError, OSError) as e:
        return result(False, None, f"could not start: {e}")
    # wait with a hard deadline, keeping the lease alive; a hung drive never blocks past it
    while True:
        remaining = deadline + 30 - time.monotonic()
        if remaining <= 0:
            return result(False, None, "drive not responding (onboarding did not finish in time)")
        try:
            payload = fut.result(timeout=min(15.0, remaining))
            break
        except TimeoutError:
            if tick() is False:
                return result(False, None, "lease lost", lease_lost=True)
            continue
        except Refused as e:
            return result(False, None, str(e))
        except Exception as e:  # noqa: BLE001 - reported, never raised into the daemon
            return result(False, None, f"{type(e).__name__}: {e}"[:500])
    payload["phase"] = ob["phase"]
    payload["onboard_id"] = ob.get("onboard_id")
    return result(True, payload, None)


def onboard_capable(cfg: WorkerConfig) -> bool:
    """Advertised as the `onboard` capability: a projects root on HomeData (the mini)."""
    return any(
        r == str(HOMEDATA_MOUNT) or r.startswith(str(HOMEDATA_MOUNT) + os.sep) for r in cfg.projects_roots
    )
