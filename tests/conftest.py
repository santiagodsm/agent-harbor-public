"""Shared fixtures: real git bare repos with the harbor hooks installed, in temp dirs."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# The tests always run on the example settings, never on a real harbor.toml of this machine.
os.environ["HARBOR_CONFIG"] = str(ROOT / "src" / "agent_harbor" / "harbor.example.toml")
GATEWAY = ROOT / "gateway"
BACKUP = ROOT / "backup"
PY = "/usr/bin/python3"  # the interpreter the mini will use (3.9)

ZERO = "0" * 40


def git(*args, cwd=None, env=None, check=True):
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=check, capture_output=True, text=True
    )


@pytest.fixture(autouse=True)
def _awareness_switches_legacy(tmp_path_factory):
    """Task 0083 (A7): the attention policy and the summaries replace direct notices and the 07:30
    digest when their switches are on (production default: no file = all on). Every suite written
    before A7 tests the direct paths, so tests run with `attention_delivery` and `summaries` OFF
    unless a test points the switches elsewhere (tests/test_attention.py does). This is also the
    proof that `false` restores the old behaviour unchanged. Task 0087 (A6): `learn` and
    `consolidate` are off too, so no learning step is queued behind an older suite's leases. Task 0121
    (W1): `weather` is off too (no refresh step queued, no worker fetch: tests never reach the
    network); tests/test_weather_w1.py turns it on with a fake HTTP client. Integration 0117: every
    night switch (switches.NIGHT_0099: replan, job_repair, mail_actions, messages_watch, browser, ...)
    is off too, so an older suite's failure never queues a replan or a job repair, no worker step
    reaches chat.db, the Mail store, a real browser or the network; each package suite turns its own
    switch on with explicit fakes (S3 0114: tests/test_subscriptions_s3.py turns `subscriptions` on
    with a fake search and a fake session)."""
    import json

    from agent_harbor.awareness import switches as SW

    p = tmp_path_factory.mktemp("aw-switches") / "awareness.json"
    off = {"attention_delivery": False, "summaries": False, "learn": False, "consolidate": False}
    off.update({k: False for k in SW.NIGHT_0099})
    # integration 0138 review: the 2026-11-15 night's keys (switches.NIGHT_1115: chat_lane ...
    # voice_replies, family_folder) are NOT switched off here: every suite runs with their
    # production default (on), so a legacy test that drifts from the shipped behaviour fails.
    p.write_text(json.dumps(off))
    SW.set_path(p)
    yield p
    SW.set_path(None)


class Harbor:
    """A fake `harbor` home: repos dir, data dir, one bare repo with hooks, one working clone."""

    def __init__(self, tmp: Path, repo: str = "sandbox"):
        self.tmp = tmp
        self.repos = tmp / "repos"
        self.data = tmp / "data"
        self.logs = tmp / "logs"
        self.config = tmp / "config"
        self.config.mkdir()
        # mirror deploy keys (dummy files; no ssh is run). Mirror tests pass it as HARBOR_SSH_DIR;
        # it is not in env() because harbor-merge's environment allowlist refuses it.
        self.ssh = tmp / "ssh"
        self.ssh.mkdir()
        self.repos.mkdir()
        self.data.mkdir()
        self.logs.mkdir()
        self.repo = repo
        self.bare = self.repos / f"{repo}.git"
        git("init", "-q", "--bare", "-b", "main", str(self.bare))
        subprocess.run(
            [str(GATEWAY / "install-hooks.sh"), str(self.bare)], check=True, capture_output=True
        )
        self.work = tmp / "work"
        git("init", "-q", "-b", "main", str(self.work))
        git("config", "user.email", "t@example.com", cwd=self.work)
        git("config", "user.name", "tester", cwd=self.work)
        (self.work / "README").write_text("hello\n")
        git("add", "README", cwd=self.work)
        git("commit", "-q", "-m", "init", cwd=self.work)
        git("remote", "add", "origin", str(self.bare), cwd=self.work)

    def env(self, agent=None, via_ssh=False, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith("HARBOR_")}
        e.update(
            {
                "HARBOR_REPOS_DIR": str(self.repos),
                "HARBOR_DATA_DIR": str(self.data),
                "HARBOR_LOG_DIR": str(self.logs),
                "HARBOR_CONFIG_DIR": str(self.config),
                "HARBOR_NO_MIRROR": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
            }
        )
        if agent is not None:
            e["HARBOR_AGENT"] = agent
        if via_ssh:
            e["HARBOR_VIA_SSH"] = "1"
        e.update(extra)
        return e

    def push(self, refspec, agent=None, via_ssh=False, cwd=None, extra_args=()):
        return git(
            "push", *extra_args, "origin", refspec,
            cwd=cwd or self.work, env=self.env(agent, via_ssh), check=False,
        )

    def mirror_remote(self, name: str, owner: str = "owner", key: str = None):
        """A fake GitHub repo for the post-receive mirror: a local bare repo reached through the
        allowed alias url form "github-test:<owner>/<name>.git" (url.insteadOf in the
        authoritative repo's config, so no ssh runs). `key` creates that deploy key file."""
        root = self.tmp / "github"
        path = root / owner / f"{name}.git"
        path.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", "-b", "main", str(path))
        git("--git-dir", str(self.bare), "config", f"url.{root}/.insteadOf", "github-test:")
        if key:
            (self.ssh / key).write_text("dummy deploy key\n")
        return f"github-test:{owner}/{name}.git", path

    def commit(self, name: str, cwd=None):
        cwd = cwd or self.work
        (Path(cwd) / name).write_text(name + "\n")
        git("add", name, cwd=cwd)
        git("commit", "-q", "-m", name, cwd=cwd)
        return git("rev-parse", "HEAD", cwd=cwd).stdout.strip()

    def audit(self):
        db = self.data / "gateway.sqlite"
        if not db.exists():
            return []
        con = sqlite3.connect(str(db))
        rows = con.execute(
            "SELECT agent, via_ssh, ref, decision, reason FROM push_audit ORDER BY id"
        ).fetchall()
        con.close()
        return rows

    def owners(self):
        db = self.data / "gateway.sqlite"
        con = sqlite3.connect(str(db))
        rows = con.execute("SELECT repo, ref, agent FROM branch_owner ORDER BY ref").fetchall()
        con.close()
        return rows


_REAL_STATE = [
    Path.home() / "agent-system" / "journal.sqlite",
    Path.home() / "agent-system" / "config" / "worker.gitconfig",
    Path.home() / "agent-system" / "data",
    Path.home() / "agent-system" / "logs" / "claude-audit.jsonl",
    Path.home() / "agent-system" / "sessions",
    Path.home() / "agent-system" / "agent-tools",  # task 0074: personal tools (MacBook)
    Path.home() / "agent-harbor" / "agent-tools",  # task 0074: personal tools (mini)
    Path.home() / "agent-workspaces" / "agent-harbor-sandbox",  # dev/review worktrees and clones
    Path.home() / "agent-workspaces" / "conversations",
]


@pytest.fixture(autouse=True, scope="session")
def _never_touch_real_worker_state():
    """Tests must never create real worker or coordinator state in ~/agent-system or
    ~/agent-workspaces (CLAUDE.md: offline): journal, git config, data, worktrees, conversations."""
    before = {p: p.exists() for p in _REAL_STATE}
    yield
    created = [str(p) for p in _REAL_STATE if p.exists() and not before[p]]
    assert not created, f"tests created real worker state: {created}"


@pytest.fixture(autouse=True)
def _close_sqlite_connections(monkeypatch):
    """Close every sqlite3 connection a test opened (Harness/Database, Journal, ad-hoc ones).
    Unclosed ones are kept alive by the app and service objects the tests build and are not
    collected, so a full run used to end with ~300 open descriptors (db, -wal, -shm each)."""
    opened = []
    real = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    yield
    for conn in opened:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _open_fds() -> int:
    try:
        return len(os.listdir("/dev/fd"))
    except OSError:
        return -1


@pytest.fixture(autouse=True, scope="session")
def _no_fd_leak_across_the_suite():
    """A full run must not accumulate open descriptors (the review worker runs this suite under
    launchd's 256 soft limit raised to 8192, but a leak per test still grows without bound)."""
    before = _open_fds()
    yield
    import gc

    gc.collect()
    after = _open_fds()
    if before >= 0 and after >= 0:
        assert after - before <= FD_LEAK_BUDGET, f"open descriptors grew from {before} to {after}"


FD_LEAK_BUDGET = 40


@pytest.fixture
def harbor(tmp_path):
    return Harbor(tmp_path)


@pytest.fixture
def fake_ssh(tmp_path):
    """Return a factory: fake_ssh(agent) -> path of a script usable as GIT_SSH_COMMAND.

    git calls `<ssh> <host> "<git-command>"`; the script drops the host and runs harbor-shell
    with SSH_ORIGINAL_COMMAND set, exactly like sshd's forced command would.
    """

    def make(agent: str) -> Path:
        script = tmp_path / f"fake-ssh-{agent}"
        script.write_text(
            "#!/bin/sh\n"
            "shift\n"
            'export SSH_ORIGINAL_COMMAND="$*"\n'
            f'exec {PY} "{GATEWAY / "harbor-shell"}" {agent}\n'
        )
        script.chmod(0o700)
        return script

    return make


class _NoBrowserInTests:
    """The browser backend every test gets unless it sets its own (api.set_backend): it never starts
    a host, never binds a port and never launches Chromium."""

    def running(self):
        return None

    def ensure(self, *a, **kw):
        return False, "not now: the browser is disabled in tests", {}

    def call(self, *a, **kw):
        return {"ok": False, "text": "the browser is disabled in tests"}

    def stop(self, *a, **kw):
        return None


@pytest.fixture(autouse=True)
def _no_real_data_in_tests(monkeypatch, tmp_path_factory):
    """Integration 0117 (fix i): no test reaches real data on the machine that runs the suite.
    - browser (B1): a refusing backend, playwright reported missing and no Chromium under the real
      home, so the browser_probe preview and any browser.open stop before a launch;
      tests/test_browser_b1.py swaps in its own fakes.
    - messages (M1): HARBOR_MESSAGES_DB points at a missing file in a temp dir, never
      ~/Library/Messages/chat.db; tests/test_messages_m1.py passes its own fixture paths.
    - mail (X1 mail_auth preview, harbor-mail, L1): HARBOR_MAIL_ALLOWLIST points at a missing
      temp file, so a port built from the environment answers "not set up" before it opens the
      Mail store or Contacts; mail suites pass their own allowlist and Mail fixture.
    Mail (X1/L1), weather (W1), replan (F2) and job repair (F3) are covered by their switches,
    which _awareness_switches_legacy turns off; their suites turn them on with explicit fakes."""
    from agent_harbor.browser import api as browser_api
    from agent_harbor.browser import driver as browser_driver

    browser_api.set_backend(_NoBrowserInTests())
    monkeypatch.setattr(browser_driver, "playwright_installed", lambda: False)
    real_chromium = browser_driver.chromium_present
    # 0143c: the REAL Agent Harbor homes (~/agent-harbor, and $HARBOR_HOME of the machine running
    # the suite) are never looked at; temp test homes are. The guard used to refuse anything under
    # $HOME, which also refused the test's own tmp_path whenever TMPDIR lives under $HOME (a dev
    # task on the mini runs with TMPDIR=~/agent-workspaces/<project>/tmp/task-<id>), so
    # test_browser_b1.py::test_health_lines failed there and nowhere else.
    from agent_harbor.browser import paths as browser_paths

    real_homes = {(Path.home() / "agent-harbor").resolve(), browser_paths.home().resolve()}
    base = tmp_path_factory.getbasetemp().resolve()
    real_homes = {h for h in real_homes if not h.is_relative_to(base)}

    def chromium_present(browsers):
        b = Path(browsers).resolve()
        if any(b.is_relative_to(h) for h in real_homes):
            return None
        return real_chromium(browsers)

    monkeypatch.setattr(browser_driver, "chromium_present", chromium_present)
    # S1b (0120): the school brief's family-calendar step never reaches harbor-mac, the real
    # engine-connectors.json or the real ledger: a refusing helper and temp engine settings
    # (tests/test_school_s1b.py passes its own fakes explicitly)
    from agent_harbor import school_worker
    from agent_harbor.engine import executor as X
    from agent_harbor.worker.engine_email import EngineSettings

    eng_tmp = tmp_path_factory.mktemp("no-engine")

    class _NoCalendarInTests:
        supports_alarms = False

        def call(self, group, cmd, params=None, extra=None):
            return X.HelperResult(3, {"ok": False, "error": "not_installed", "service": group})

    monkeypatch.setattr(school_worker, "CAL_HELPER", lambda settings: _NoCalendarInTests())
    monkeypatch.setattr(
        school_worker,
        "_engine_settings",
        lambda settings: settings
        or EngineSettings(
            state_dir=eng_tmp / "state",
            helper=eng_tmp / "harbor-mac",
            connectors=eng_tmp / "engine-connectors.json",
        ),
    )
    if not os.environ.get("HARBOR_MAIL_ALLOWLIST"):
        monkeypatch.setenv("HARBOR_MAIL_ALLOWLIST", str(tmp_path_factory.mktemp("no-mail") / "allow.json"))
    if not os.environ.get("HARBOR_MESSAGES_DB"):
        monkeypatch.setenv("HARBOR_MESSAGES_DB", str(tmp_path_factory.mktemp("no-chat") / "chat.db"))
    yield
    browser_api.set_backend(None)
