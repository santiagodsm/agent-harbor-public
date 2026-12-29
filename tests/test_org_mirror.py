"""Task 0030: a second, shared mirror target (example-org/agent-harbor) next to the legacy
GitHub mirror. Offline: both "GitHub" targets are local bare repos; the hook runs in the
foreground (HARBOR_MIRROR_FOREGROUND=1) through real git pushes into the Harbor test repo."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import time

import pytest
from conftest import GATEWAY, PY, Harbor, git

HOOK = GATEWAY / "hooks" / "post-receive"
A = "macbook-worker"


@pytest.fixture
def h(tmp_path):
    return Harbor(tmp_path)


def remote(h, name, target=None):
    """(url, path) of a fake GitHub repo; with `target`, its default deploy key exists."""
    key = None if target is None else "github-deploy-sandbox--%s" % target
    return h.mirror_remote(name, key=key)


@pytest.fixture
def targets(h):
    """legacy harbor-mirror -> gh.git (force + prune-tags), harbor-mirrors: org -> org.git."""
    gh_url, gh = h.mirror_remote("gh", key="github-deploy-sandbox")
    org_url, org = remote(h, "org", "org")
    (h.bare / "harbor-mirror").write_text(gh_url + "\n")
    (h.bare / "harbor-mirrors").write_text(
        "# shared org repo, fast-forward only\norg %s\n" % org_url)
    return gh, org


def load_hook():
    """The hook as a module (in-process unit tests of its helpers)."""
    loader = importlib.machinery.SourceFileLoader("post_receive_hook", str(HOOK))
    spec = importlib.util.spec_from_loader("post_receive_hook", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def run_hook(h, *args):
    return subprocess.run([PY, str(HOOK), *args], env=env(h), capture_output=True, text=True)


def env(h, agent="coordinator", via_ssh=False):
    e = h.env(agent, via_ssh, HARBOR_MIRROR_FOREGROUND="1", HARBOR_SSH_DIR=str(h.ssh))
    e.pop("HARBOR_NO_MIRROR")
    return e


def push(h, *refs, agent="coordinator", via_ssh=False):
    r = git("push", "origin", *refs, cwd=h.work, env=env(h, agent, via_ssh), check=False)
    assert r.returncode == 0, r.stderr  # the primary push never fails because of a mirror
    return r


def sha(path, ref="refs/heads/main"):
    return git("rev-parse", "-q", "--verify", ref, cwd=path, check=False).stdout.strip()


def refnames(path):
    return git("for-each-ref", "--format=%(refname)", cwd=path).stdout.split()


def log(h):
    return (h.logs / "mirror.log").read_text()


def foreign_commit(h, target, branch="main", msg="foreign"):
    """Someone else (a teammate) pushes `branch` straight to the target repo."""
    other = h.tmp / ("clone-" + msg)
    git("clone", "-q", str(target), str(other), check=False)
    git("-C", str(other), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q",
        "--allow-empty", "-m", msg)
    git("-C", str(other), "push", "-q", "origin", "HEAD:refs/heads/%s" % branch)
    return git("-C", str(other), "rev-parse", "HEAD").stdout.strip()


def refuse_pushes(target):
    hook = target / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    return hook


def test_main_and_tags_reach_both_targets(h, targets):
    gh, org = targets
    git("tag", "v1", cwd=h.work)
    push(h, "main", "v1")
    main = sha(h.bare)
    for t in (gh, org):
        assert sha(t) == main
        assert refnames(t) == ["refs/heads/main", "refs/tags/v1"]
    text = log(h)
    assert "mirror sandbox/github verified refs/heads/main" in text
    assert "mirror sandbox/org verified refs/heads/main" in text
    assert "(refs/heads/main + tags, ff-only)" in text  # the org target is never forced
    assert "DIVERGENCE" not in text and "NON-FAST-FORWARD" not in text


def test_full_history_on_first_push(h, targets):
    _gh, org = targets
    h.commit("second")
    push(h, "main")
    count = git("rev-list", "--count", "main", cwd=org).stdout.strip()
    assert count == git("rev-list", "--count", "main", cwd=h.bare).stdout.strip() == "2"


def test_worker_branches_are_never_published(h, targets):
    gh, org = targets
    push(h, "main")
    push(h, "main:task/1-x", agent=A, via_ssh=True)
    for t in (gh, org):
        assert refnames(t) == ["refs/heads/main"]


def test_org_branches_and_tags_are_never_pruned(h, targets):
    _gh, org = targets
    push(h, "main")
    teammate = foreign_commit(h, org, "luis/feature", "luis")
    git("--git-dir", str(org), "tag", "luis-v0", teammate)
    h.commit("next")
    push(h, "main")
    assert sha(org) == sha(h.bare)
    assert sha(org, "refs/heads/luis/feature") == teammate
    assert sha(org, "refs/tags/luis-v0") == teammate


def test_failing_legacy_target_does_not_block_org(h, targets):
    gh, org = targets
    refuse_pushes(gh)
    push(h, "main")
    assert sha(org) == sha(h.bare) and sha(gh) == ""
    text = log(h)
    assert "MIRROR DIVERGENCE sandbox: mirror github" in text
    assert "mirror sandbox/org verified" in text


def test_failing_org_target_does_not_block_legacy(h, targets):
    gh, org = targets
    refuse_pushes(org)
    push(h, "main")
    assert sha(gh) == sha(h.bare) and sha(org) == ""
    text = log(h)
    assert "MIRROR DIVERGENCE sandbox: mirror org" in text and "no pushover.env" in text
    assert "mirror sandbox/github verified" in text


def test_unreachable_target_does_not_block_others(h, targets):
    gh, _org = targets
    _u, org2 = remote(h, "org2", "org2")
    (h.ssh / "github-deploy-sandbox--gone").write_text("k\n")
    (h.bare / "harbor-mirrors").write_text(
        "gone github-test:owner/missing.git\norg2 github-test:owner/org2.git\n")
    push(h, "main")
    assert sha(gh) == sha(h.bare) == sha(org2)
    assert "MIRROR DIVERGENCE sandbox: mirror gone" in log(h)


def test_non_fast_forward_on_org_is_refused_and_logged(h, targets):
    gh, org = targets
    push(h, "main")
    theirs = foreign_commit(h, org)  # someone moved main on the org repo
    ours = h.commit("ours")
    push(h, "main")
    assert sha(org) == theirs  # never force-pushed
    assert sha(gh) == ours  # the legacy target still overwrites (its policy since task 0003)
    text = log(h)
    assert "MIRROR NON-FAST-FORWARD sandbox: org main" in text and "not forced" in text
    assert "no pushover.env" in text


def test_non_fast_forward_unsent_alert_is_retried(h, targets):
    """No pushover.env: nothing was sent, so no dedupe state is written and every attempt
    reports it (finding 6: state only when an alert really went out)."""
    _gh, org = targets
    push(h, "main")
    foreign_commit(h, org)
    h.commit("ours")
    push(h, "main")
    h.commit("ours2")
    push(h, "main")
    text = log(h)
    assert text.count("MIRROR NON-FAST-FORWARD") == 2
    assert text.count("no pushover.env, alert not sent") == 2
    assert "alert already sent" not in text
    assert not list(h.logs.glob("mirror-*.alert"))


def test_alert_once_state_only_after_a_sent_alert(h, monkeypatch):
    mod = load_hook()
    monkeypatch.setenv("HARBOR_LOG_DIR", str(h.logs))
    results = iter(["alert failed: URLError", "alert sent"])
    sent = []
    monkeypatch.setattr(mod, "pushover", lambda t, m: sent.append(m) or next(results))
    assert mod.alert_once("r", "org", "non-fast-forward", "m", "abc") == "alert failed: URLError"
    assert not list(h.logs.glob("*.alert"))  # failed: no state, the next attempt retries
    assert mod.alert_once("r", "org", "non-fast-forward", "m", "abc") == "alert sent"
    assert mod.alert_once("r", "org", "non-fast-forward", "m", "abc") == "alert already sent"
    assert len(sent) == 2
    # another kind on the same target has its own state (a tag alert never resets main's)
    monkeypatch.setattr(mod, "pushover", lambda t, m: "alert sent")
    assert mod.alert_once("r", "org", "tag-rejected", "m", "refs/tags/v1") == "alert sent"
    assert mod.alert_once("r", "org", "non-fast-forward", "m", "abc") == "alert already sent"
    assert mod.alert_once("r", "org", "non-fast-forward", "m", "def") == "alert sent"


def test_resync_repairs_a_lost_push_on_the_next_activity(h, targets):
    _gh, org = targets
    hook = refuse_pushes(org)  # GitHub "down" during the merge
    push(h, "main")
    assert sha(org) == ""
    hook.unlink()  # GitHub is back
    stamp = h.logs / "mirror-sandbox.resync"
    # within the interval: a worker push does not re-sync
    push(h, "main:task/1-x", agent=A, via_ssh=True)
    assert sha(org) == ""
    old = time.time() - 3600
    os.utime(stamp, (old, old))
    push(h, "main:task/1-y", agent=A, via_ssh=True)
    assert sha(org) == sha(h.bare)
    assert "mirror sandbox/org resync: main differs" in log(h)
    assert "mirror sandbox/github resync" not in log(h)  # already in sync: untouched


def test_manual_catch_up_of_one_target(h):
    """The deploy runbook's one-time catch-up: main existed before the target was configured."""
    push(h, "main")  # no mirror files yet: nothing happens
    url, org = remote(h, "org", "org")
    (h.bare / "harbor-mirrors").write_text("org %s\n" % url)
    r = run_hook(h, "--mirror", str(h.bare), "sandbox", "org")
    assert r.returncode == 0, r.stderr
    assert sha(org) == sha(h.bare)
    r = run_hook(h, "--mirror", str(h.bare), "other", "org")
    assert r.returncode == 2  # repo name must match the git dir


def test_bad_config_lines_are_skipped_and_logged(h, targets):
    gh, org = targets
    u = "github-test:owner/org.git"
    (h.bare / "harbor-mirrors").write_text(
        "org %s\n"
        "evil --upload-pack=touch\n"
        "Bad_Name %s\n"
        "org %s\n"
        "x %s mirror\n"
        "a--b %s\n" % (u, u, u, u, u))
    push(h, "main")
    assert sha(org) == sha(gh) == sha(h.bare)
    text = log(h)
    assert "harbor-mirrors line 2: bad url" in text
    assert "line 3: bad target name" in text
    assert "line 4: duplicate target name org" in text
    assert "line 5: unknown option mirror" in text
    assert "line 6: bad target name" in text  # "--" would make key names ambiguous
    assert "/x " not in text  # the target with a bad option is not used at all


def test_explicit_options_force_and_prune_tags(h):
    """A non-legacy target can opt into the legacy policy (not used for the org repo)."""
    url, t = remote(h, "own", "own")
    (h.bare / "harbor-mirrors").write_text("own %s force prune-tags\n" % url)
    push(h, "main")
    foreign_commit(h, t)
    git("--git-dir", str(t), "tag", "stray", "main")
    h.commit("x")
    push(h, "main")
    assert sha(t) == sha(h.bare)
    assert "refs/tags/stray" not in refnames(t)


# ---------------------------------------------------------------- review fixes (2026-10-27)


def test_target_without_its_key_is_skipped_never_pushed_with_another(h, targets):
    """Finding 1: a missing key file never falls back to ssh's other keys."""
    gh, org = targets
    (h.ssh / "github-deploy-sandbox--org").unlink()
    push(h, "main")
    assert sha(gh) == sha(h.bare) and sha(org) == ""
    text = log(h)
    assert "MIRROR CONFIG sandbox: harbor-mirrors line 2: deploy key" in text
    assert "github-deploy-sandbox--org missing, target org skipped" in text
    assert "mirror sandbox/org" not in text
    # explicit key= that does not exist: same
    (h.bare / "harbor-mirrors").write_text("org github-test:owner/org.git key=nope\n")
    r = run_hook(h, "--mirror", str(h.bare), "sandbox", "org")
    assert r.returncode == 1 and sha(org) == ""
    assert "nope missing, target org skipped" in log(h)


def test_legacy_target_without_key_is_skipped(h, targets):
    gh, org = targets
    (h.ssh / "github-deploy-sandbox").unlink()
    push(h, "main")
    assert sha(gh) == "" and sha(org) == sha(h.bare)
    assert "MIRROR CONFIG sandbox: harbor-mirror: deploy key" in log(h)


def test_target_env_ssh_options(h):
    """Findings 1 + 4: always -i <key> + IdentitiesOnly, keepalives, connect timeout."""
    mod = load_hook()
    e = mod.target_env({"key": "/k/github-deploy-r--org"})
    cmd = e["GIT_SSH_COMMAND"].split()
    assert cmd[:3] == ["ssh", "-i", "/k/github-deploy-r--org"]
    for opt in ("IdentitiesOnly=yes", "BatchMode=yes", "ConnectTimeout=20",
                "ServerAliveInterval=15", "ServerAliveCountMax=4"):
        assert opt in cmd and cmd[cmd.index(opt) - 1] == "-o"


def test_url_allowlist_and_default_key_name(h, monkeypatch):
    """Findings 5 + 7."""
    mod = load_hook()
    for ok in ("github-agent-harbor--org:example-org/agent-harbor.git",
               "github-agent-harbor:your-github-user/agent-harbor.git",
               "git@github.com:example-org/agent-harbor.git"):
        assert mod.valid_url(ok), ok
    for bad in ("/tmp/x.git", "file:///tmp/x.git", "ext::sh -c touch% /tmp/p",
                "https://github.com/a/b.git", "ssh://git@github.com/a/b.git",
                "-oProxyCommand=x:a/b.git", "alias:-a/b.git", "alias:a/b", "alias:a/b/c.git",
                "git@evil.com:a/b.git", "alias:../b.git", "alias:a/.git"):
        assert not mod.valid_url(bad), bad
    monkeypatch.setenv("HARBOR_SSH_DIR", str(h.ssh))
    (h.bare / "harbor-mirrors").write_text("org github-test:owner/org.git\n")
    (h.ssh / "github-deploy-sandbox--org").write_text("k\n")
    targets, errors = mod.mirror_targets(str(h.bare), "sandbox")
    assert errors == [] and targets[0]["key"] == str(h.ssh / "github-deploy-sandbox--org")
    (h.bare / "harbor-mirror").write_text(str(h.tmp / "local.git") + "\n")
    _t, errors = mod.mirror_targets(str(h.bare), "sandbox")
    assert errors == ["harbor-mirror: unusable url"]


def tag_on_target(target, tag, commit):
    git("--git-dir", str(target), "tag", tag, commit)


def test_tag_conflict_is_its_own_kind_not_a_main_failure(h, targets):
    """Finding 2: a teammate already has tag v2 on the org repo at another commit. Our v2 is
    refused (never overwritten), main still goes through, the run is not a main failure."""
    gh, org = targets
    push(h, "main")
    teammate = foreign_commit(h, org, "luis/feature", "luis")
    tag_on_target(org, "v2", teammate)
    h.commit("release")
    git("tag", "v2", cwd=h.work)
    git("tag", "v3", cwd=h.work)
    push(h, "main", "v2", "v3")
    assert sha(org) == sha(h.bare)  # main went through
    assert sha(org, "refs/tags/v2") == teammate  # never overwritten
    assert sha(org, "refs/tags/v3") == sha(h.bare, "refs/tags/v3")  # the other tag arrived
    text = log(h)
    assert "mirror sandbox/org ok except 1 refused tag(s)" in text
    assert "MIRROR TAG REJECTED sandbox: org github-test:owner/org.git refused tag(s) v2 " \
           "[rejected] (already exists)" in text
    assert "no pushover.env" in text
    assert "mirror sandbox/org verified" in text
    assert "DIVERGENCE" not in text and "NON-FAST-FORWARD" not in text
    assert "mirror sandbox/org FAILED" not in text
    # manual run: exit 0 (main is fine), the tag is reported again
    r = run_hook(h, "--mirror", str(h.bare), "sandbox", "org")
    assert r.returncode == 0, r.stderr
    assert log(h).count("MIRROR TAG REJECTED") == 2
    # the legacy target (force main, prune tags) took both tags
    assert sha(gh, "refs/tags/v2") == sha(h.bare, "refs/tags/v2")


def test_main_failure_with_tag_conflict_still_fails(h, targets):
    _gh, org = targets
    push(h, "main")
    tag_on_target(org, "v2", foreign_commit(h, org))  # teammate moved main AND owns v2
    h.commit("ours")
    git("tag", "v2", cwd=h.work)
    push(h, "main", "v2")
    text = log(h)
    assert "mirror sandbox/org FAILED" in text
    assert "MIRROR NON-FAST-FORWARD" in text and "MIRROR TAG REJECTED" in text


def test_resync_pushes_missing_tags_but_not_conflicting_ones(h, targets):
    """Finding 2: the re-sync compares tag names too (ls-remote --tags)."""
    _gh, org = targets
    git("tag", "v1", cwd=h.work)
    push(h, "main", "v1")
    hook = refuse_pushes(org)  # GitHub down while the tag is pushed
    h.commit("rel")
    git("tag", "v2", cwd=h.work)
    stamp = h.logs / "mirror-sandbox.resync"
    push(h, "v2")  # only a tag: main unchanged
    assert sha(org, "refs/tags/v2") == ""
    hook.unlink()
    push(h, "main")  # main in sync again; then the tag goes missing on the target
    assert sha(org) == sha(h.bare)
    git("--git-dir", str(org), "update-ref", "-d", "refs/tags/v2")  # tag lost on the target
    old = time.time() - 3600
    os.utime(stamp, (old, old))
    push(h, "main:task/1-x", agent=A, via_ssh=True)
    assert sha(org, "refs/tags/v2") == sha(h.bare, "refs/tags/v2")
    assert "mirror sandbox/org resync: 1 tag(s) missing" in log(h)
    assert "mirror sandbox/github resync" not in log(h)
    # a tag name the target has at another commit is not "missing": no push on re-sync
    teammate = foreign_commit(h, org, "luis/x", "luis")
    git("--git-dir", str(org), "update-ref", "refs/tags/v1", teammate)
    before = log(h).count("resync")
    os.utime(stamp, (old, old))
    push(h, "main:task/1-y", agent=A, via_ssh=True)
    assert log(h).count("resync") == before
    assert sha(org, "refs/tags/v1") == teammate

