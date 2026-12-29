"""Task 0039 folder projects codable: coordinator + worker, end to end and offline.

A real folder repo in a temp "Projects" root, the real gateway (harbor-shell, hooks, harbor-merge)
reached through a fake ssh that maps the worker key to its identity (test_phase3's World), the
coordinator's onboarding state machine, and the worker's folder_check runner. The HomeData volume
guard is replaced by a no-op and the HomeData-only rule is relaxed for the temp root (both are
tested on their own below)."""

from __future__ import annotations

import dataclasses
import functools
import getpass
import json
import subprocess
import sys
import time

import pytest
import test_phase3_review_merge as p3
from conftest import git
from phase1_helpers import AUTH, MINI_TOKEN

from agent_harbor.coordinator.folder_onboard import onboard_lease, repo_name_for
from agent_harbor.merge_gate import HarborMergeClient
from agent_harbor.project_topics import ProjectRef, bind_project
from agent_harbor.worker import folder_check

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACLs (chmod +a)")

FOLDER = "My Proj"
REPO = "my-proj"
THREAD = 41
NO_VOLUME_CHECK = lambda *a: None  # noqa: E731


def make_folder(path, origin="https://example.invalid/me/my-proj.git"):
    git("init", "-q", "-b", "main", str(path))
    git("config", "user.email", "t@example.com", cwd=path)
    git("config", "user.name", "tester", cwd=path)
    (path / "pyproject.toml").write_text('[project]\nname = "x"\n[tool.pytest.ini_options]\n')
    (path / "app.py").write_text("print('hi')\n")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "init", cwd=path)
    if origin:
        git("remote", "add", "origin", origin, cwd=path)
    return git("rev-parse", "main", cwd=path).stdout.strip()


class FolderWorld:
    def __init__(self, tmp, monkeypatch, machine="mini-worker"):
        self.w = p3.World(tmp, monkeypatch)
        self.h = self.w.h
        self.root = tmp / "Projects"
        self.root.mkdir()
        self.folder = self.root / FOLDER
        self.folder.mkdir()
        self.sha = make_folder(self.folder)
        self.h.service.cfg = dataclasses.replace(self.h.cfg, projects_root=self.root)
        menv = {k: v for k, v in self.w.gw.env().items() if k.startswith("HARBOR_")}
        menv["HARBOR_REPO_READER"] = getpass.getuser()
        self.h.service.merge = HarborMergeClient(p3.MERGE, env=menv)
        ref = ProjectRef(machine, FOLDER, str(self.folder))
        self.binding = bind_project(self.h.db, "personal", AUTH, ref, THREAD, f"telegram:{AUTH}")
        monkeypatch.setattr(folder_check, "onboard_capable", lambda cfg: True)

    def worker(self):
        d = self.w.worker(MINI_TOKEN, review=False, dev=False)
        d.cfg = dataclasses.replace(d.cfg, projects_roots=(str(self.root),))
        d.run_onboard_task = functools.partial(
            folder_check.run_onboard_task, volume_check=NO_VOLUME_CHECK, homedata_only=False
        )
        d.register()  # capabilities now include onboard
        return d

    def row(self):
        rows = self.h.db.query("SELECT * FROM folder_onboard ORDER BY onboard_id DESC")
        return rows[0] if rows else None

    def texts(self):
        return [r["text"] for r in self.h.db.outbound() if r["message_thread_id"] == THREAD]

    def markups(self):
        return [
            json.loads(r["reply_markup"])
            for r in self.h.db.outbound()
            if r["message_thread_id"] == THREAD and r["reply_markup"]
        ]

    def bare(self):
        return self.w.gw.repos / f"{REPO}.git"

    def folder_git(self, *args):
        return git(*args, cwd=self.folder, check=False).stdout.strip()


@pytest.fixture
def fw(tmp_path, monkeypatch):
    return FolderWorld(tmp_path, monkeypatch)


def test_repo_name_derivation():
    assert repo_name_for("My Proj") == "my-proj"
    assert repo_name_for("MediaApp") == "mediaapp"
    assert repo_name_for("__x__.y") == "x-y"
    assert repo_name_for("ñ") is None
    assert len(repo_name_for("a" * 100)) == 63


async def test_onboarding_end_to_end_then_dev(fw):
    worker = fw.worker()
    await fw.w.press(f"fo:mk:{fw.binding}")
    row = fw.row()
    assert (
        row["state"] == "checking"
        and row["repo"] == REPO
        and row["branch"] == f"task/onboard-{row['onboard_id']}"
    )
    assert any("Nothing is changed yet" in t for t in fw.texts())

    # the lease carries the onboarding step; only an `onboard` worker may take it
    task = fw.h.db.task(row["check_task_id"])
    assert task["required_capability"] == "onboard" and task["target_agent"] == "mini-worker"
    res = worker.run_once()
    assert res["status"] == "completed", fw.h.db.task(row["check_task_id"])["error"]
    row = fw.row()
    assert row["state"] == "ready" and row["main_sha"] == fw.sha
    assert row["test_command"] == "uv run pytest -q" and row["test_command_source"] == "detected"
    confirm = fw.texts()[-1]
    assert "secret scan of the whole history: clean" in confirm and "pre-harbor-origin" in confirm
    buttons = [b["callback_data"] for b in fw.markups()[-1]["inline_keyboard"][0]]
    assert buttons == [f"fo:go:{row['onboard_id']}", f"fo:no:{row['onboard_id']}"]
    assert not fw.bare().exists()  # nothing created before the confirm
    assert fw.folder_git("remote", "get-url", "origin").startswith("https://example.invalid")

    # confirm: the gateway runs the pipeline round -> create-repo through the merge client
    await fw.w.press(f"fo:go:{row['onboard_id']}")
    row = fw.row()
    assert row["state"] == "publishing" and row["confirmed_by"] == f"telegram:{AUTH}"
    assert (fw.bare() / "hooks" / "update").is_symlink()
    res = worker.run_once()
    assert res["status"] == "completed", fw.h.db.task(fw.row()["publish_task_id"])["error"]
    assert fw.row()["state"] == "seeding"
    fw.h.service.advance_pipeline()
    row = fw.row()
    assert row["state"] == "done", row["reason"]

    # the bare repo's main is the folder's main; the folder is a clone of it
    assert git("--git-dir", str(fw.bare()), "rev-parse", "refs/heads/main").stdout.strip() == fw.sha
    assert fw.folder_git("remote", "get-url", "origin") == f"harbor@mini:{REPO}"
    assert fw.folder_git("remote", "get-url", "pre-harbor-origin").startswith("https://example.invalid")
    assert fw.folder_git("config", "branch.main.merge") == "refs/heads/main"
    assert fw.folder_git("status", "--porcelain") == ""
    p = fw.h.db.project(REPO)
    assert p["gateway_repo"] == REPO and p["home_agent"] == "mini-worker"
    assert p["folder_path"] == str(fw.folder) and p["test_command"] == "uv run pytest -q"
    b = fw.h.db.one("SELECT * FROM project_binding WHERE binding_id=?", (fw.binding,))
    assert b["project"] == REPO
    assert "is codable" in fw.texts()[-1]

    # a /dev task on it now works, also by the folder's own name
    tid = fw.h.service.submit_dev(AUTH, THREAD, FOLDER.lower(), "add a test", None, 9001)
    t = fw.h.db.task(tid)
    assert t["kind"] == "dev" and t["project"] == REPO

    # pressing again: already codable, nothing new
    await fw.w.press(f"fo:mk:{fw.binding}")
    assert "already codable" in fw.texts()[-1]


@pytest.mark.parametrize(
    "damage, reason",
    [
        ("untracked", "uncommitted changes or untracked files (notes.txt)"),
        ("modified", "uncommitted changes"),
        ("no-main", "has no main branch"),
        ("other-branch", "not main; check out main first"),
        ("hooks-config", "keys that could run code"),
    ],
)
async def test_check_stops_and_touches_nothing(fw, damage, reason):
    worker = fw.worker()
    if damage == "untracked":
        (fw.folder / "notes.txt").write_text("x\n")
    elif damage == "modified":
        (fw.folder / "app.py").write_text("changed\n")
    elif damage == "no-main":
        git("branch", "-m", "main", "master", cwd=fw.folder)
    elif damage == "other-branch":
        git("checkout", "-q", "-b", "feature", cwd=fw.folder)
    elif damage == "hooks-config":
        git("config", "core.hooksPath", "/tmp/evil", cwd=fw.folder)
    before = (fw.folder / ".git" / "config").read_text()
    await fw.w.press(f"fo:mk:{fw.binding}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "stopped" and reason in row["reason"], row["reason"]
    assert reason in fw.texts()[-1]
    assert not fw.bare().exists()
    assert (fw.folder / ".git" / "config").read_text() == before
    # a stopped attempt does not block a new one
    await fw.w.press(f"fo:mk:{fw.binding}")
    assert fw.row()["state"] == "checking"


async def test_secret_in_history_stops_without_echoing_it(fw):
    worker = fw.worker()
    fake = "123456789:" + "Ab1_" * 8 + "xyz"  # telegram-bot-token shape, built at runtime
    (fw.folder / "config.py").write_text(f"TOKEN = '{fake}'\n")
    git("add", "config.py", cwd=fw.folder)
    git("commit", "-q", "-m", "oops", cwd=fw.folder)
    git("rm", "-q", "config.py", cwd=fw.folder)
    git("commit", "-q", "-m", "remove", cwd=fw.folder)  # gone from the tip, still in history
    await fw.w.press(f"fo:mk:{fw.binding}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "stopped"
    assert "possible secrets in the history: config.py: telegram-bot-token" in row["reason"]
    assert all(fake not in t for t in fw.texts()) and fake not in row["reason"]
    assert not fw.bare().exists()


async def test_tracked_database_file_refuses_onboarding(fw):
    """Review fix 8: a .sqlite/.db file anywhere in main's history refuses the folder."""
    worker = fw.worker()
    (fw.folder / "data.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)
    git("add", "data.db", cwd=fw.folder)
    git("commit", "-q", "-m", "db", cwd=fw.folder)
    git("rm", "-q", "data.db", cwd=fw.folder)
    git("commit", "-q", "-m", "gone from the tip", cwd=fw.folder)
    await fw.w.press(f"fo:mk:{fw.binding}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "stopped" and "database files (data.db)" in row["reason"]
    assert not fw.bare().exists()


async def test_confirm_lists_files_the_secret_scan_skipped(fw):
    """Review fix 8: binary/archive blobs are named in the confirm message, not called clean."""
    worker = fw.worker()
    (fw.folder / "logo.png").write_bytes(b"\x89PNG\r\n" + b"\x00" * 32)
    (fw.folder / "blob.bin").write_bytes(b"\x00\x01\x02" * 10)
    git("add", "-A", cwd=fw.folder)
    git("commit", "-q", "-m", "binaries", cwd=fw.folder)
    await fw.w.press(f"fo:mk:{fw.binding}")
    worker.run_once()
    assert fw.row()["state"] == "ready"
    confirm = fw.texts()[-1]
    assert "whole history: clean" not in confirm
    assert "2 file(s) it could not read" in confirm
    assert "logo.png (binary)" in confirm and "blob.bin (binary)" in confirm


async def test_main_moved_after_check_stops_publish_and_keeps_origin(fw):
    worker = fw.worker()
    await fw.w.press(f"fo:mk:{fw.binding}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "ready"
    (fw.folder / "later.py").write_text("x\n")
    git("add", "later.py", cwd=fw.folder)
    git("commit", "-q", "-m", "later", cwd=fw.folder)
    await fw.w.press(f"fo:go:{row['onboard_id']}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "stopped" and "main moved since the check" in row["reason"]
    assert fw.folder_git("remote", "get-url", "origin").startswith("https://example.invalid")
    # the empty bare repo stays (create-repo is idempotent; the next attempt reuses it)
    assert (
        git("--git-dir", str(fw.bare()), "rev-parse", "--verify", "-q", "main", check=False).returncode != 0
    )


async def test_existing_repo_with_its_own_main_stops_and_keeps_origin(fw):
    """Review fix 2: a name collision ("My App" / "my_app" -> my-app) must not point the folder at
    an unrelated repo: create-repo answers created=false with a main, so onboarding stops."""
    worker = fw.worker()
    await fw.w.press(f"fo:mk:{fw.binding}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "ready"
    fw.h.service.merge.create_repo(REPO)  # someone else's repo, with its own main
    bare = str(fw.bare())
    tree = subprocess.run(["git", "--git-dir", bare, "mktree"], input="", capture_output=True,
                          text=True, check=True).stdout.strip()
    other = git("--git-dir", bare, "commit-tree", tree, "-m", "other").stdout.strip()
    git("--git-dir", bare, "update-ref", "refs/heads/main", other)
    await fw.w.press(f"fo:go:{row['onboard_id']}")
    row = fw.row()
    assert row["state"] == "stopped" and "already exists with its own main" in row["reason"]
    assert row["publish_task_id"] is None
    assert worker.run_once() is None  # no publishing task
    assert fw.folder_git("remote", "get-url", "origin").startswith("https://example.invalid")
    assert git("--git-dir", bare, "rev-parse", "main").stdout.strip() == other


async def test_cancel_and_no_test_command_and_explicit_command(fw):
    worker = fw.worker()
    (fw.folder / "pyproject.toml").write_text('[project]\nname = "x"\n')
    git("commit", "-q", "-am", "no pytest", cwd=fw.folder)
    await fw.w.press(f"fo:mk:{fw.binding}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "stopped" and "no test command found" in row["reason"]
    # /codable <command> in the topic supplies it
    fw.h.service.onboard.command(AUTH, THREAD, "make check", 777, f"telegram:{AUTH}")
    worker.run_once()
    row = fw.row()
    assert row["state"] == "ready" and row["test_command"] == "make check"
    assert row["test_command_source"] == "owner"
    await fw.w.press(f"fo:no:{row['onboard_id']}")
    assert fw.row()["state"] == "cancelled" and not fw.bare().exists()
    assert "unchanged" in fw.texts()[-1]


async def test_buttons_refuse_strangers_and_groups(fw):
    await fw.w.press(f"fo:mk:{fw.binding}", user_id=AUTH + 1)
    await fw.w.press(f"fo:mk:{fw.binding}", chat_type="group")
    assert fw.row() is None  # the gateway rejected both before the coordinator saw them
    # and the coordinator re-validates on its own
    cb = fw.h.service.approval_callback
    assert cb(AUTH + 1, AUTH + 1, "private", f"fo:mk:{fw.binding}") == ("Not allowed.", False)
    assert cb(AUTH, -100, "group", f"fo:mk:{fw.binding}") == ("Not allowed.", False)
    assert cb(AUTH, AUTH, "private", "fo:xx:1") == ("Unknown button.", False)
    assert fw.row() is None


def test_macbook_folders_are_deferred(tmp_path, monkeypatch):
    fw = FolderWorld(tmp_path, monkeypatch, machine="macbook-worker")
    text = fw.h.service.onboard.start(AUTH, THREAD, fw.binding, f"telegram:{AUTH}")
    assert "MacBook folder" in text and "come later" in text
    assert fw.row() is None


def test_dev_on_an_uncodable_mini_folder_offers_the_button(fw):
    assert fw.h.service.submit_dev(AUTH, THREAD, "my", "do x", None, 5) is None
    assert "press Make codable" in fw.texts()[-1]
    assert fw.markups()[-1]["inline_keyboard"][0][0]["callback_data"] == f"fo:mk:{fw.binding}"


def test_lease_part_and_stopped_task_frees_the_folder(fw):
    text = fw.h.service.onboard.start(AUTH, THREAD, fw.binding, f"telegram:{AUTH}")
    assert "Checking" in text
    row = fw.row()
    with fw.h.db.tx() as c:
        assert onboard_lease(c, row["check_task_id"]) == {
            "onboard_id": row["onboard_id"],
            "phase": "check",
            "path": str(fw.folder),
            "repo": REPO,
            "branch": row["branch"],
        }
        c.execute("UPDATE task SET status='cancelled' WHERE task_id=?", (row["check_task_id"],))
    fw.h.service.advance_pipeline()
    assert fw.row()["state"] == "stopped"


def test_onboard_task_without_an_attempt_is_never_leased_as_a_chat(fw, monkeypatch):
    """Review fix 4: an `onboard` task whose onboarding row is gone (or moved on) is cancelled at
    lease time, not run as a plain chat with the folder as workdir; and the worker refuses an
    onboard-capability lease that carries no onboarding data."""
    import agent_harbor.coordinator.folder_onboard as fo

    worker = fw.worker()
    fw.h.service.onboard.start(AUTH, THREAD, fw.binding, f"telegram:{AUTH}")
    row = fw.row()
    with fw.h.db.tx() as c:
        c.execute("DELETE FROM folder_onboard WHERE onboard_id=?", (row["onboard_id"],))
    assert worker.run_once() is None
    t = fw.h.db.task(row["check_task_id"])
    assert t["status"] == "cancelled" and "onboarding" in t["error"]
    # worker side: a lease that requires `onboard` but carries empty onboarding data is refused
    # by the onboarding runner, never handed to the chat runner
    fw.h.service.onboard.start(AUTH, THREAD, fw.binding, f"telegram:{AUTH}")
    row = fw.row()
    monkeypatch.setattr(fo, "onboard_lease", lambda c, tid: {})
    worker.run_task = lambda *a, **k: pytest.fail("an onboard task ran as a chat")
    worker.run_once()
    t = fw.h.db.task(row["check_task_id"])
    assert t["status"] == "failed" and "invalid onboarding lease" in t["error"]


# ---- worker rules on their own ------------------------------------------------------------------


def _task(path, phase="check", **kw):
    ob = {"onboard_id": 1, "phase": phase, "path": str(path), "repo": REPO, "branch": "task/onboard-1"}
    ob.update(kw)
    return {"task_id": 1, "agent_id": "mini-worker", "onboard": ob}


def test_worker_refuses_folders_outside_homedata(fw):
    cfg = dataclasses.replace(fw.h.worker_cfg(), projects_roots=(str(fw.root),))
    res = folder_check.run_onboard_task(cfg, _task(fw.folder), "Shelly", volume_check=NO_VOLUME_CHECK)
    assert not res.ok and "only Mac mini folders under HomeData/Projects" in res.error


def test_worker_refuses_paths_outside_its_roots_and_bad_leases(fw, tmp_path):
    cfg = dataclasses.replace(fw.h.worker_cfg(), projects_roots=(str(fw.root),))
    run = functools.partial(
        folder_check.run_onboard_task,
        cfg,
        agent_label="Shelly",
        volume_check=NO_VOLUME_CHECK,
        homedata_only=False,
    )
    assert "not under this worker's project roots" in run(_task(tmp_path)).error
    assert "invalid repo name" in run(_task(fw.folder, repo="../x")).error
    assert "invalid onboarding branch" in run(_task(fw.folder, branch="main")).error
    assert "needs the checked main sha" in run(_task(fw.folder, phase="publish")).error
    ok = run(_task(fw.folder))
    assert ok.ok and json.loads(ok.result)["onboard"]["main_sha"] == fw.sha


def test_hung_drive_never_blocks_past_the_deadline(fw, monkeypatch):
    cfg = dataclasses.replace(fw.h.worker_cfg(), projects_roots=(str(fw.root),))
    monkeypatch.setattr(folder_check, "JOB_TIMEOUT_S", -29.5)  # deadline + 30 s grace = 0.5 s

    def hung(*a):  # a git call stuck on the drive (uninterruptible wait)
        time.sleep(3)

    monkeypatch.setattr(folder_check, "inspect_folder", hung)
    t0 = time.monotonic()
    res = folder_check.run_onboard_task(
        cfg, _task(fw.folder), "Shelly", volume_check=NO_VOLUME_CHECK, homedata_only=False
    )
    assert not res.ok and "drive not responding" in res.error
    assert time.monotonic() - t0 < 2.5
