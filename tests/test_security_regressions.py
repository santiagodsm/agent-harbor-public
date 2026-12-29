"""Regression tests for the 2026-10-25 security review (ported from the reviewer's attack
scripts). Each test reproduces an attack that succeeded before the fix and must now be denied.

Findings: 1 repo-name case alias, 2 ref-name case alias, 3 phantom ownership claims,
5 mirror publishes worker branches, 6 any approver accepted, 7 risk-policy gaps,
8 harbor-merge trusts writable install/env paths, 9 hook PATH and backup-serve symlinks.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess

import pytest
from conftest import GATEWAY, PY, ROOT, ZERO, Harbor, git

MERGE = GATEWAY / "harbor-merge"
A, B = "macbook-worker", "mini-worker"
APPROVER = "telegram:1000000001"


# ---------------------------------------------------------------- helpers (from the attack scripts)


@pytest.fixture
def h(tmp_path):
    return Harbor(tmp_path)


def fake(h, agent, shell=GATEWAY / "harbor-shell"):
    s = h.tmp / ("ssh-" + agent)
    s.write_text('#!/bin/sh\nshift\nexport SSH_ORIGINAL_COMMAND="$*"\nexec %s "%s" %s\n'
                 % (PY, shell, agent))
    s.chmod(0o700)
    return str(s)


def sshpush(h, agent, url, *args):
    env = h.env()
    env["GIT_SSH_COMMAND"] = fake(h, agent)
    return git("push", url, *args, cwd=h.work, env=env, check=False)


def hm(h, *args, **extra):
    return subprocess.run([PY, str(MERGE), *args], env=h.env(**extra), capture_output=True,
                          text=True)


def write(h, name, text=None):
    p = h.work / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text if text is not None else name)
    git("add", name, cwd=h.work)
    git("commit", "-qm", name, cwd=h.work)
    return git("rev-parse", "HEAD", cwd=h.work).stdout.strip()


def tip(h, ref):
    return git("rev-parse", "-q", "--verify", ref, cwd=h.bare, check=False).stdout.strip()


def refs(h):
    return git("for-each-ref", "--format=%(refname)", cwd=h.bare).stdout.split()


def setup_change(h):
    """main exists; A pushed task/7-x through the gateway and opened a change."""
    assert h.push("main", agent="coordinator").returncode == 0
    git("checkout", "-qb", "f", "main", cwd=h.work)
    sa = write(h, "a_code.py")
    r = sshpush(h, A, "harbor@fake:sandbox", "HEAD:refs/heads/task/7-x")
    assert r.returncode == 0, r.stderr
    assert hm(h, "open-change", "sandbox", "task/7-x").returncode == 0
    return sa


def pkt(s):
    b = s.encode()
    return b"%04x" % (len(b) + 4) + b


def raw_push(h, agent, repo, cmds, revs):
    """Hand-crafted receive-pack session (sends old values git's client never would)."""
    pack = subprocess.run(["git", "pack-objects", "--stdout", "--revs", "-q"],
                          input=("\n".join(revs) + "\n").encode(), cwd=h.work,
                          capture_output=True).stdout
    body = b""
    for i, (old, new, ref) in enumerate(cmds):
        body += pkt("%s %s %s" % (old, new, ref) + ("\0report-status" if i == 0 else "") + "\n")
    body += b"0000" + pack
    env = h.env()
    env["SSH_ORIGINAL_COMMAND"] = "git-receive-pack '%s'" % repo
    return subprocess.run([PY, str(GATEWAY / "harbor-shell"), agent], input=body, env=env,
                          capture_output=True)


# ---------------------------------------------------------------- finding 1: repo-name case alias


def test_repo_case_alias_self_review_denied(h):
    sa = setup_change(h)
    sb = write(h, "b_backdoor.py")
    for alias in ("SANDBOX", "Sandbox", "sandboX"):
        r = sshpush(h, B, "harbor@fake:%s" % alias, "HEAD:refs/heads/task/7-x")
        assert r.returncode != 0 and "invalid repository name" in r.stderr, r.stderr
    assert tip(h, "refs/heads/task/7-x") == sa
    assert h.owners() == [("sandbox", "refs/heads/task/7-x", A)]
    # B can still publish a review branch, but merging B's code under A's change is impossible
    assert sshpush(h, B, "harbor@fake:sandbox", "HEAD:refs/heads/review/7-x").returncode == 0
    hm(h, "record-review", "sandbox", "task/7-x", sb, "approve")
    hm(h, "record-test", "sandbox", "task/7-x", sb, "pass", "pytest")
    r = hm(h, "sandbox", "task/7-x", sb)
    assert r.returncode == 1 and "branch tip" in r.stderr
    assert git("rev-parse", "main", cwd=h.bare).stdout.strip() != sb


def test_repo_case_alias_read_denied(h):
    env = h.env()
    env["GIT_SSH_COMMAND"] = fake(h, A)
    r = git("ls-remote", "harbor@fake:SANDBOX", env=env, cwd=h.work, check=False)
    assert r.returncode != 0 and "harbor: denied" in r.stderr


def test_harbor_merge_rejects_repo_case_alias(h):
    setup_change(h)
    r = hm(h, "open-change", "SANDBOX", "task/7-x")
    assert r.returncode == 1 and "invalid repo name" in r.stderr


def test_hook_rejects_mismatched_harbor_repo(h):
    """Defense in depth: HARBOR_REPO must equal the canonical name of the repo being written."""
    r = h.push("main:task/1-x", agent=A, via_ssh=True)
    assert r.returncode == 0
    env = h.env(A, True, HARBOR_REPO="SANDBOX")
    r = git("push", "origin", "main:task/2-x", cwd=h.work, env=env, check=False)
    assert r.returncode != 0 and "does not match repository" in r.stderr


# ---------------------------------------------------------------- finding 2: ref-name case alias


def test_ref_case_alias_push_denied(h):
    sa = setup_change(h)
    write(h, "b2.py")
    r = sshpush(h, B, "harbor@fake:sandbox",
                "--force-with-lease=refs/heads/task/7-X:%s" % sa, "HEAD:refs/heads/task/7-X")
    assert r.returncode != 0
    assert tip(h, "refs/heads/task/7-x") == sa


def test_ref_case_alias_raw_receive_pack_denied(h):
    sa = setup_change(h)
    sb = write(h, "b2.py")
    r = raw_push(h, B, "sandbox", [(sa, sb, "refs/heads/task/7-X")], [sb, "^" + sa])
    assert b"invalid worker ref name" in r.stderr, r.stderr[-500:]
    assert tip(h, "refs/heads/task/7-x") == sa
    assert h.owners() == [("sandbox", "refs/heads/task/7-x", A)]


@pytest.mark.parametrize("ref", [
    "refs/heads/task/7-X", "refs/heads/TASK/7-x", "refs/heads/Task/7-x", "refs/heads/review/Ab",
    "refs/heads/task/7..x", "refs/heads/task/a//b", "refs/heads/task/-x", "refs/heads/task/x.lock",
    "refs/heads/task/été",
])
def test_worker_ref_names_must_be_lowercase_ascii(h, ref):
    assert h.push("main", agent="coordinator").returncode == 0
    r = raw_push(h, A, "sandbox", [(ZERO, tip(h, "refs/heads/main"), ref)], [])
    assert ref not in refs(h)
    assert h.owners() == []
    if b"invalid worker ref name" not in r.stderr:  # git itself rejected the name first
        assert b"harbor" not in r.stderr or b"denied" in r.stderr


def test_ownership_compared_case_insensitively(h):
    """A legacy row for a case alias (written by the old hook) still blocks the owner check."""
    setup_change(h)
    con = sqlite3.connect(str(h.data / "gateway.sqlite"))
    con.execute("INSERT INTO branch_owner VALUES ('sandbox', 'refs/heads/task/7-X', ?, 'x')", (B,))
    con.commit()
    con.close()
    write(h, "more.py")
    r = sshpush(h, A, "harbor@fake:sandbox", "HEAD:refs/heads/task/7-x")
    assert r.returncode != 0 and "owned by mini-worker" in r.stderr
    r = hm(h, "record-review", "sandbox", "task/7-x", "0" * 40, "approve")
    assert r.returncode == 1


# ---------------------------------------------------------------- finding 3: phantom claims


def test_atomic_failed_push_leaves_no_claim(h):
    assert h.push("main", agent="coordinator").returncode == 0
    r = sshpush(h, A, "harbor@fake:sandbox", "--atomic",
                "main:refs/heads/review/99-future", "main:refs/heads/nope")
    assert r.returncode != 0
    assert h.owners() == []
    assert "refs/heads/review/99-future" not in refs(h)
    r = sshpush(h, B, "harbor@fake:sandbox", "main:refs/heads/review/99-future")
    assert r.returncode == 0, r.stderr
    assert h.owners() == [("sandbox", "refs/heads/review/99-future", B)]


def test_atomic_push_against_main_leaves_no_claim(h):
    assert h.push("main", agent="coordinator").returncode == 0
    write(h, "new.py")  # so the main update is really sent (and denied)
    r = sshpush(h, A, "harbor@fake:sandbox", "--atomic",
                "HEAD:refs/heads/review/99-future", "HEAD:refs/heads/main")
    assert r.returncode != 0 and "only the coordinator" in r.stderr
    assert h.owners() == []
    assert "refs/heads/review/99-future" not in refs(h)
    r = sshpush(h, B, "harbor@fake:sandbox", "main:refs/heads/review/99-future")
    assert r.returncode == 0, r.stderr


def test_stale_owner_row_without_ref_is_unowned(h):
    assert h.push("main", agent="coordinator").returncode == 0
    con = sqlite3.connect(str(h.data / "gateway.sqlite"))
    con.execute("INSERT INTO branch_owner VALUES ('sandbox', 'refs/heads/task/5-stale', ?, 'x')", (A,))
    con.commit()
    con.close()
    r = sshpush(h, B, "harbor@fake:sandbox", "main:refs/heads/task/5-stale")
    assert r.returncode == 0, r.stderr
    assert h.owners() == [("sandbox", "refs/heads/task/5-stale", B)]


def test_existing_ref_without_owner_is_locked(h):
    """If a claim was never recorded the branch fails closed instead of being up for grabs."""
    sa = setup_change(h)
    con = sqlite3.connect(str(h.data / "gateway.sqlite"))
    con.execute("DELETE FROM branch_owner")
    con.commit()
    con.close()
    write(h, "x.py")
    r = sshpush(h, B, "harbor@fake:sandbox", "HEAD:refs/heads/task/7-x")
    assert r.returncode != 0 and "without a recorded owner" in r.stderr
    assert tip(h, "refs/heads/task/7-x") == sa
    assert hm(h, "open-change", "sandbox", "task/7-y").returncode == 1


# ---------------------------------------------------------------- finding 5: mirror


@pytest.fixture
def mirrored(h):
    url, mirror = h.mirror_remote("github-mirror", key="github-deploy-sandbox")
    (h.bare / "harbor-mirror").write_text(url + "\n")
    return mirror


def mirror_env(h, agent=None, via_ssh=False):
    env = h.env(agent, via_ssh, HARBOR_MIRROR_FOREGROUND="1", HARBOR_SSH_DIR=str(h.ssh))
    env.pop("HARBOR_NO_MIRROR")
    return env


def test_mirror_publishes_only_main_and_tags(h, mirrored):
    env = mirror_env(h, A, True)
    assert git("push", "origin", "main:task/1-x", cwd=h.work, env=env, check=False).returncode == 0
    assert git("for-each-ref", cwd=mirrored).stdout == ""  # worker branch push mirrors nothing
    git("tag", "v1", cwd=h.work)
    env = mirror_env(h, "coordinator")
    assert git("push", "origin", "main", "v1", cwd=h.work, env=env, check=False).returncode == 0
    names = git("for-each-ref", "--format=%(refname)", cwd=mirrored).stdout.split()
    assert names == ["refs/heads/main", "refs/tags/v1"]
    log = (h.logs / "mirror.log").read_text()
    assert "verified refs/heads/main" in log and "DIVERGENCE" not in log


def test_mirror_overwrites_foreign_main(h, mirrored):
    other = h.tmp / "other"
    git("clone", "-q", str(mirrored), str(other), check=False)
    git("-C", str(other), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q",
        "--allow-empty", "-m", "foreign")
    git("-C", str(other), "push", "-q", "origin", "HEAD:main")
    env = mirror_env(h, "coordinator")
    assert git("push", "origin", "main", cwd=h.work, env=env, check=False).returncode == 0
    assert git("rev-parse", "main", cwd=mirrored).stdout == git("rev-parse", "main", cwd=h.bare).stdout


def test_mirror_divergence_is_logged(h, mirrored):
    hook = mirrored / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    env = mirror_env(h, "coordinator")
    assert git("push", "origin", "main", cwd=h.work, env=env, check=False).returncode == 0
    log = (h.logs / "mirror.log").read_text()
    assert "MIRROR DIVERGENCE" in log and "no pushover.env" in log


def test_post_receive_never_uses_push_mirror():
    src = (GATEWAY / "hooks" / "post-receive").read_text()
    assert 'args = ["push", "--porcelain"]' in src  # explicit refspecs follow, never --mirror
    assert "push --mirror" not in src and '"push", "--mirror"' not in src


# ---------------------------------------------------------------- finding 6: approver allowlist


@pytest.fixture
def high_change(h):
    setup = setup_change(h)
    del setup
    sha = write(h, "gateway/evil.py")
    assert sshpush(h, A, "harbor@fake:sandbox", "HEAD:refs/heads/task/7-x").returncode == 0
    assert sshpush(h, B, "harbor@fake:sandbox", "--force",
                   "HEAD:refs/heads/review/7-x").returncode == 0
    assert hm(h, "record-review", "sandbox", "task/7-x", sha, "approve").returncode == 0
    assert hm(h, "record-test", "sandbox", "task/7-x", sha, "pass", "pytest").returncode == 0
    return sha


@pytest.mark.parametrize("who", [A, B, "coordinator", "owner", "telegram:1", "x"])
def test_record_approval_rejects_non_allowlisted(h, high_change, who):
    r = hm(h, "record-approval", "sandbox", "task/7-x", high_change, who)
    assert r.returncode == 1 and "not an allowed human approver" in r.stderr


def test_record_approval_default_allowlist_and_merge(h, high_change):
    r = hm(h, "record-approval", "sandbox", "task/7-x", high_change, APPROVER)
    assert r.returncode == 0, r.stderr
    r = hm(h, "sandbox", "task/7-x", high_change)
    assert r.returncode == 0, r.stderr


def test_approvers_config_overrides_and_is_checked(h, high_change):
    cfg = h.config / "approvers.json"
    cfg.write_text(json.dumps({"approvers": ["telegram:42"]}))
    cfg.chmod(0o600)
    assert hm(h, "record-approval", "sandbox", "task/7-x", high_change, APPROVER).returncode == 1
    assert hm(h, "record-approval", "sandbox", "task/7-x", high_change, "telegram:42").returncode == 0
    cfg.chmod(0o620)
    r = hm(h, "record-approval", "sandbox", "task/7-x", high_change, "telegram:42")
    assert r.returncode == 1 and "group/world writable" in r.stderr
    cfg.chmod(0o600)
    cfg.write_text(json.dumps({"approvers": [A]}))
    r = hm(h, "record-approval", "sandbox", "task/7-x", high_change, "telegram:42")
    assert r.returncode == 1 and "non-human" in r.stderr


def test_merge_ignores_approval_rows_from_non_approvers(h, high_change):
    ahash = hm(h, "action-hash", "sandbox", "task/7-x", high_change).stdout.strip()
    con = sqlite3.connect(str(h.data / "agent.sqlite"))
    con.execute("INSERT INTO approval (change_id, sha, action_hash, expires_at, decided_by, decision)"
                " VALUES (1, ?, ?, '2999-01-01T00:00:00Z', ?, 'approve')", (high_change, ahash, B))
    con.commit()
    con.close()
    r = hm(h, "sandbox", "task/7-x", high_change)
    assert r.returncode == 1 and "not allowed" in r.stderr


# ---------------------------------------------------------------- finding 7: risk policy


def load_merge_module():
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("harbor_merge_sec", str(MERGE))
    spec = importlib.util.spec_from_loader("harbor_merge_sec", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("path", [
    "scripts/bootstrap-harbor.sh", ".claude/settings.json", "CLAUDE.md", "docs/CLAUDE.md",
    "pyproject.toml", "uv.lock", "src/agent_harbor/coordinator/merge.py", "launchd/x.plist",
    "backup/harbor-backup", ".github/actions/x/action.yml",
    # mini-worker review of f3992e6: worker, gateway, config and db code; git attribute files
    "src/agent_harbor/worker/daemon.py", "src/agent_harbor/worker/sub/x.py",
    "src/agent_harbor/gateway/telegram.py", "src/agent_harbor/config.py",
    "src/agent_harbor/db/schema.sql", "src/agent_harbor/db/migrate.py",
    ".gitattributes", "docs/.gitattributes", "a/b/.GitAttributes", ".gitmodules",
    # review 0008b: test files that decide which tests skip (skipped tests are code nobody ran)
    "tests/capabilities.py", "tests/conftest.py", "tests/sub/conftest.py", "conftest.py",
])
def test_risk_policy_covers_control_paths(path):
    mod = load_merge_module()
    policy = json.loads((GATEWAY / "risk-policy.json").read_text())
    import re
    assert any(re.match(mod.glob_to_regex(p), path, re.IGNORECASE) for p in policy["high"]), path


def test_symlink_addition_is_high_risk(h):
    setup_change(h)
    os.symlink("../../etc/hosts", h.work / "docs_link")
    git("add", "docs_link", cwd=h.work)
    git("commit", "-qm", "link", cwd=h.work)
    sha = git("rev-parse", "HEAD", cwd=h.work).stdout.strip()
    assert sshpush(h, A, "harbor@fake:sandbox", "HEAD:refs/heads/task/7-x").returncode == 0
    assert sshpush(h, B, "harbor@fake:sandbox", "HEAD:refs/heads/review/7-x").returncode == 0
    assert hm(h, "record-review", "sandbox", "task/7-x", sha, "approve").returncode == 0
    assert hm(h, "record-test", "sandbox", "task/7-x", sha, "pass", "pytest").returncode == 0
    r = hm(h, "sandbox", "task/7-x", sha)
    assert r.returncode == 1 and "docs_link (symlink)" in r.stderr


def _merge_with_evidence(h, sha):
    assert sshpush(h, A, "harbor@fake:sandbox", "HEAD:refs/heads/task/7-x").returncode == 0
    assert sshpush(h, B, "harbor@fake:sandbox", "--force",
                   "HEAD:refs/heads/review/7-x").returncode == 0
    assert hm(h, "record-review", "sandbox", "task/7-x", sha, "approve").returncode == 0
    assert hm(h, "record-test", "sandbox", "task/7-x", sha, "pass", "pytest").returncode == 0
    return hm(h, "sandbox", "task/7-x", sha)


def test_file_mode_change_is_high_risk(h):
    setup_change(h)  # README exists on main as 100644, outside every high pattern
    git("update-index", "--chmod=+x", "README", cwd=h.work)
    git("commit", "-qm", "chmod", cwd=h.work)
    sha = git("rev-parse", "HEAD", cwd=h.work).stdout.strip()
    r = _merge_with_evidence(h, sha)
    assert r.returncode == 1 and "high risk" in r.stderr
    assert "README (mode 100644 -> 100755)" in r.stderr


def test_submodule_addition_is_high_risk(h):
    setup_change(h)
    gitlink = git("rev-parse", "HEAD", cwd=h.work).stdout.strip()
    git("update-index", "--add", "--cacheinfo", "160000,%s,vendor/lib" % gitlink, cwd=h.work)
    git("commit", "-qm", "submodule", cwd=h.work)
    sha = git("rev-parse", "HEAD", cwd=h.work).stdout.strip()
    r = _merge_with_evidence(h, sha)
    assert r.returncode == 1 and "vendor/lib (submodule)" in r.stderr


def test_plain_low_risk_change_still_low(h):
    setup_change(h)
    sha = write(h, "docs/notes.md")
    r = _merge_with_evidence(h, sha)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["risk"] == "low"


# ---------------------------------------------------------------- finding 8: install integrity


@pytest.fixture
def installed(tmp_path):
    d = tmp_path / "bin"
    d.mkdir(mode=0o700)
    for f in ("harbor-merge", "harbor_common.py", "schema_agent.sql", "risk-policy.json"):
        shutil.copy2(GATEWAY / f, d / f)
        (d / f).chmod(0o700 if f == "harbor-merge" else 0o600)
    return d


def run_installed(d, *args, env=None):
    return subprocess.run([PY, str(d / "harbor-merge"), *args], capture_output=True, text=True,
                          env=env)


def test_installed_harbor_merge_runs_from_private_dir(installed):
    r = run_installed(installed, "action-hash", "sandbox", "task/1-x", "a" * 40)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("target, mode", [
    ("risk-policy.json", 0o620), ("schema_agent.sql", 0o602), ("harbor_common.py", 0o660),
    (".", 0o770), (".", 0o707),
])
def test_writable_install_refused(installed, target, mode):
    (installed / target).chmod(mode)
    r = run_installed(installed, "action-hash", "sandbox", "task/1-x", "a" * 40)
    assert r.returncode == 1 and "untrusted install directory" in r.stderr


def test_symlinked_install_file_refused(installed, tmp_path):
    (installed / "risk-policy.json").unlink()
    os.symlink(str(GATEWAY / "risk-policy.json"), str(installed / "risk-policy.json"))
    r = run_installed(installed, "action-hash", "sandbox", "task/1-x", "a" * 40)
    assert r.returncode == 1 and "symlink" in r.stderr


def test_env_cannot_redirect_policy_or_schema(h, high_change, tmp_path):
    lax = tmp_path / "lax.json"
    lax.write_text(json.dumps({"high": ["nothing/**"]}))
    r = hm(h, "sandbox", "task/7-x", high_change, HARBOR_RISK_POLICY=str(lax),
           HARBOR_AGENT_SCHEMA=str(tmp_path / "missing.sql"))
    assert r.returncode == 1 and "high risk" in r.stderr


def test_bootstrap_installs_merge_dependencies():
    src = (ROOT / "scripts" / "bootstrap-harbor.sh").read_text()
    for name in ("gateway/harbor-merge", "gateway/harbor_common.py", "gateway/schema_agent.sql",
                 "gateway/risk-policy.json", "backup/harbor_backup_common.py"):
        assert '"$SRC"/' + name in src, name


# ---------------------------------------------------------------- finding 9: PATH, backup-serve


def test_hooks_get_system_only_path(h):
    hook = h.bare / "hooks" / "pre-receive"
    out = h.tmp / "path.txt"
    hook.write_text('#!/bin/sh\necho "$PATH" > %s\n' % out)
    hook.chmod(0o700)
    assert sshpush(h, A, "harbor@fake:sandbox", "main:refs/heads/task/1-x").returncode == 0
    path = out.read_text().strip().split(":")
    # git prepends its own exec-path; everything harbor-shell adds is system-only
    assert path[-2:] == ["/usr/bin", "/bin"], path
    assert not any(p.startswith(("/usr/local", "/opt/homebrew")) for p in path), path


def serve(staging, command):
    env = dict(os.environ, HARBOR_BACKUP_STAGING=str(staging), SSH_ORIGINAL_COMMAND=command)
    return subprocess.run([PY, str(GATEWAY / "harbor-backup-serve")], env=env,
                          capture_output=True, timeout=60)


def test_backup_serve_refuses_symlinks(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("do not serve")
    (staging / "agent-harbor-20260101-0300.sha256").write_text("ok\n")
    os.symlink(str(secret), str(staging / "agent-harbor-20260102-0300.dmg"))
    listing = serve(staging, "list")
    assert listing.returncode == 0
    assert listing.stdout.decode().splitlines()[0].startswith("agent-harbor-20260101-0300.sha256\t")
    assert len(listing.stdout.decode().splitlines()) == 1
    r = serve(staging, "get agent-harbor-20260102-0300.dmg")
    assert r.returncode == 1 and b"denied" in r.stderr and b"do not serve" not in r.stdout
    assert serve(staging, "get agent-harbor-20260101-0300.sha256").stdout == b"ok\n"
    link = tmp_path / "staging-link"
    os.symlink(str(staging), str(link))
    assert serve(link, "list").returncode == 1


# ---------------------------------------------------------------- check-gateway-live.sh


