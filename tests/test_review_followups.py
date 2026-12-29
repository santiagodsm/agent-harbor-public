"""Task 0011: follow-ups from the independent reviews of Phases 4 and 5.

1 project memory comes only from the coordinator's read of the authoritative bare repo
2 POST /v1/agent-messages needs the task's current lease on a non-final task
3 only plan/chat tasks may spawn children
6 /usage counts local runs from task.route, the worker's claim is diagnostics only
7 install-mini.sh: root-created entries in /Users/harbor, launchd log files, backup kickstart
8 pushover.env key names unified (PUSHOVER_APP_TOKEN / PUSHOVER_USER_KEY, old names accepted)
(4 plists and 5 qwen3:8b size are covered in test_phase5_watchdog.py / test_phase5_local.py.)
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest
from conftest import git
from phase1_helpers import MACBOOK_TOKEN, MINI_TOKEN, Harness
from test_phase3_review_merge import REPO, World

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts" / "install-mini.sh"
NIGHTLY = ROOT / "backup" / "harbor-backup-nightly"
SYS_PY = "/usr/bin/python3"


def lib(func: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/zsh", "-c", f'AH_INSTALL_LIB_ONLY=1 source "$0"; {func} "$@"', str(INSTALL), *args],
        capture_output=True,
        text=True,
        env=env or {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"]},
    )


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
    for k in ("FAKE_CLAUDE_VERSION", "FAKE_PLAN", "FAKE_CLAUDE_TURNS", "FAKE_CLAUDE_INPUT"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path / "calls.jsonl"


def me() -> str:
    return subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()


# ---- 1: project memory from the authoritative bare repo only -------------------------------------


def test_project_docs_come_from_authoritative_main_never_from_a_worker(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    (world.gw.work / "DECISIONS.md").write_text("# Decisions\n- 2026-10-26: REAL decision on main\n")
    (world.gw.work / "CONTEXT.md").write_text("# Context\nreal context\n")
    git("add", "-A", cwd=world.gw.work)
    git("commit", "-q", "-m", "memory", cwd=world.gw.work)
    assert world.gw.push("main", agent="coordinator").returncode == 0
    main = world.main()
    # harbor-merge project-docs: git cat-file on the bare repo's main (no model, no worktree)
    res = world.merge.project_docs(REPO)
    assert res["revision"] == main and res["ref"] == "refs/heads/main"
    docs = {d["path"]: d for d in res["documents"]}
    assert set(docs) == {"CONTEXT.md", "DECISIONS.md"} and "REAL decision" in docs["DECISIONS.md"]["content"]
    assert world.merge.calls[-1][1:] == ["project-docs", REPO]
    for bad in ("../x", "-x", "a/b", "NoSuchRepo"):
        with pytest.raises(Exception):  # noqa: B017 - MergeDenied (client or harbor-merge)
            world.merge.project_docs(bad)

    db = world.h.db
    # a worker (any kind of execution) reports forged documents and a forged revision: ignored
    forged = {
        "revision": "e" * 40,
        "documents": [{"path": "DECISIONS.md", "revision": "e" * 40, "content": "FORGED merged decision"}],
    }
    db.record_context_report(1, 1, world.conv, "mini-worker", REPO, forged)
    assert db.one("SELECT COUNT(*) AS n FROM project_document")["n"] == 0
    assert db.project(REPO)["context_revision"] is None
    ign = db.one("SELECT * FROM audit_event WHERE operation='context.documents'")
    assert ign["result"] == "ignored" and ign["actor"] == "mini-worker"
    # the coordinator's first pipeline round reads every project from git
    world.h.service.advance_pipeline()
    rows = db.query("SELECT * FROM project_document ORDER BY path")
    assert [(r["path"], r["revision"], r["reported_by"]) for r in rows] == [
        ("CONTEXT.md", main, "coordinator"),
        ("DECISIONS.md", main, "coordinator"),
    ]
    assert db.project(REPO)["context_revision"] == main
    hit = world.h.service.search_text("REAL kind:decision")
    assert f"decision {main[:12]}" in hit and "Nothing found" in world.h.service.search_text("FORGED")
    # a re-read (after a merge, or a worker's newer claimed revision) still takes content from git
    world.h.service.review.docs_due(REPO)
    world.h.service.advance_pipeline()
    assert {r["content_sha256"] for r in db.query("SELECT * FROM project_document")} == {
        docs["CONTEXT.md"]["sha256"],
        docs["DECISIONS.md"]["sha256"],
    }
    assert db.one("SELECT COUNT(*) AS n FROM project_document WHERE reported_by<>'coordinator'")["n"] == 0
    # DECISIONS.md removed from main: its entry leaves the search index
    git("rm", "-q", "DECISIONS.md", cwd=world.gw.work)
    git("commit", "-q", "-m", "drop decisions", cwd=world.gw.work)
    assert world.gw.push("main", agent="coordinator").returncode == 0
    world.h.service.review.docs_due(REPO)
    world.h.service.advance_pipeline()
    assert db.project(REPO)["context_revision"] == world.main()
    assert "Nothing found" in world.h.service.search_text("REAL kind:decision")


def test_migration_drops_worker_reported_documents(tmp_path):
    from agent_harbor.db.repository import Database

    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    v = db.schema_version()
    assert v >= 8
    cols = {r["name"] for r in db.query("PRAGMA table_info(execution)")}
    assert {"route", "reported_route"} <= cols


# ---- 2 and 3: agent messages need the current lease; only plan/chat tasks spawn --------------------


def test_agent_message_needs_current_lease_and_children_only_for_plan_or_chat(tmp_path, fake_env):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    mini = h.register(MINI_TOKEN)
    other = h.register(MACBOOK_TOKEN)
    asyncio.run(h.send("job one", thread_id=threads["mac_mini"]))
    lease = mini.post("/v1/lease/next").json()["task"]
    tid, eid, fence = lease["task_id"], lease["execution_id"], lease["fencing_token"]
    mini.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence})
    msg = {"task_id": tid, "type": "note", "payload": {"n": 1}, "execution_id": eid, "fencing_token": fence}
    assert mini.post("/v1/agent-messages", json=msg).status_code == 200
    assert mini.post("/v1/agent-messages", json=dict(msg, fencing_token=fence + 1)).status_code == 409
    assert other.post("/v1/agent-messages", json=msg).status_code == 404  # not a participant
    no_lease = {k: v for k, v in msg.items() if k not in ("execution_id", "fencing_token")}
    assert mini.post("/v1/agent-messages", json=no_lease).status_code == 422
    # children: a review (or dev) task cannot spawn, even with its current lease
    body = {"execution_id": eid, "fencing_token": fence, "children": [{"key": "a", "prompt": "x"}]}
    with h.db.tx() as c:
        c.execute("UPDATE task SET kind='review' WHERE task_id=?", (tid,))
    r = mini.post(f"/v1/tasks/{tid}/children", json=body)
    assert r.status_code == 422 and "cannot spawn" in r.text
    assert h.db.one("SELECT COUNT(*) AS n FROM task WHERE spawned_by=?", (tid,))["n"] == 0
    with h.db.tx() as c:
        c.execute("UPDATE task SET kind='chat' WHERE task_id=?", (tid,))
    assert mini.post(f"/v1/tasks/{tid}/children", json=body).status_code == 200
    # after completion the lease is gone: no more messages from it
    done = mini.post(
        f"/v1/executions/{eid}/complete", json={"fencing_token": fence, "status": "completed", "result": "ok"}
    )
    assert done.status_code == 200
    assert mini.post("/v1/agent-messages", json=msg).status_code == 409
    rej = h.db.query("SELECT * FROM audit_event WHERE operation='api.agent_message' AND result='rejected'")
    assert len(rej) >= 2


# ---- 6: /usage from the coordinator's route --------------------------------------------------------


def test_usage_uses_task_route_not_the_workers_claim(tmp_path, fake_env):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    mini = h.register(MINI_TOKEN)
    asyncio.run(h.send("plain chat", thread_id=threads["mac_mini"]))
    lease = mini.post("/v1/lease/next").json()["task"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    assert h.db.task(lease["task_id"])["route"] is None
    r = mini.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": fence, "status": "completed", "result": "ok", "local": {"route": "local"}},
    )
    assert r.status_code == 200, r.text
    e = h.db.execution(eid)
    assert e["route"] is None and e["reported_route"] == "local"  # the claim is diagnostics only
    (row,) = h.db.usage_by_day(7)
    assert row["runs"] == 1 and row["local_runs"] == 0


# ---- 7: (removed in WP1, 2026-10-26) the root installer's ownership/LaunchDaemon checks no longer
#      exist; scripts/install-mini.sh runs as miniowner (tests/test_install_mini.py).


# ---- 8: pushover.env names -------------------------------------------------------------------------


def _harbor_common():
    spec = importlib.util.spec_from_file_location("hc_t11", ROOT / "gateway" / "harbor_common.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pushover_names_unified_old_names_still_work():
    hc = _harbor_common()
    assert hc.pushover_credentials("PUSHOVER_APP_TOKEN=t1\nPUSHOVER_USER_KEY='u1'\n") == ("t1", "u1")
    assert hc.pushover_credentials("PUSHOVER_TOKEN=t0\nPUSHOVER_USER=u0\n") == ("t0", "u0")
    both = "PUSHOVER_TOKEN=old\nPUSHOVER_APP_TOKEN=new\nPUSHOVER_USER=uold\nPUSHOVER_USER_KEY=unew\n"
    assert hc.pushover_credentials(both) == ("new", "unew")
    assert hc.pushover_credentials("# x\nPUSHOVER_APP_TOKEN=\n") == ("", "")
    src = (ROOT / "gateway" / "hooks" / "post-receive").read_text()
    assert "hc.pushover_credentials(" in src and 'values.get("PUSHOVER_TOKEN")' not in src


def test_nightly_alert_uses_keychain_tokens_on_stdin_only(tmp_path):
    """WP1: the nightly backup runs as miniowner and reads the Pushover keys from the Keychain
    (pushover-claude-token / pushover-user-key), never from a harbor-owned pushover.env."""
    app = tmp_path / "agent-harbor"
    (app / "config").mkdir(parents=True)
    (app / "config" / "secrets.env").write_text("BACKUP_PASSPHRASE=\n")  # empty: fails at once
    fake = tmp_path / "fakebin"
    fake.mkdir()
    got = tmp_path / "curl-stdin"
    (fake / "curl").write_text(f"#!/bin/sh\ncat > {got}\n")
    (fake / "security").write_text('#!/bin/sh\ncase "$3" in pushover-claude-token) echo tok-new;; '
                                   "pushover-user-key) echo usr-new;; *) exit 44;; esac\n")
    for f in ("curl", "security"):
        (fake / f).chmod(0o755)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "HARBOR_APP_ROOT": str(app),
           "HARBOR_CURL": str(fake / "curl"), "HARBOR_SECURITY_BIN": str(fake / "security")}
    r = subprocess.run(["/bin/zsh", str(NIGHTLY)], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "BACKUP_PASSPHRASE is empty" in r.stdout
    sent = got.read_text()
    assert 'form-string = "token=tok-new"' in sent and 'form-string = "user=usr-new"' in sent
    assert "tok-new" not in r.stdout + r.stderr  # never logged
