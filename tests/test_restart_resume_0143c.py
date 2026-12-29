"""0143c: restart recovery (an interrupted dev / chat / review run resumes by itself unless a
recorded external side effect makes a repeat unsafe), chat-lane messages signed by Shelly (not
Pilot), Rule 1 without model endpoints, and dev tasks based on the gateway's current main."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness
from test_chat_lane_0130 import CHAT_TOKEN, _app, _conv, _lease, _register, sw  # noqa: F401

from agent_harbor import agents as registry
from agent_harbor import lanes, resume
from agent_harbor.coordinator.service import agent_label, says
from agent_harbor.worker import runner_dev
from agent_harbor.worker.settings import WorkerConfig

SANDBOX = "agent-harbor-sandbox"


def register(h, token, caps):
    c = h.client(token)
    assert c.post("/v1/register", json={"protocol_version": 1, "capabilities": caps}).status_code == 200
    return c


def replay(c, *entries):
    r = c.post("/v1/journal/replay", json={"entries": list(entries)})
    assert r.status_code == 200, r.text
    return [x["result"] for x in r.json()["results"]]


def running(lease, *checkpoints, pid_alive=False):
    return {
        "execution_id": lease["execution_id"],
        "task_id": lease["task_id"],
        "fencing_token": lease["fencing_token"],
        "state": "running",
        "pid": 4242,
        "pid_alive": pid_alive,
        "checkpoints": [{"name": n} for n in ("started", *checkpoints)],
    }


def restart(h, client):
    """The worker went away (restart) and came back."""
    h.clock.advance(h.cfg.heartbeat_timeout_s + 1)
    h.service.maintenance()
    client.post("/v1/heartbeat", json={})


def needs_you(h, tid):
    return [r["text"] for r in h.db.outbound() if r["task_id"] == tid and "needs you" in r["text"].lower()]


def mac_conv(h, thread=5):
    h.db.save_topic(AUTH, "macbook", thread, "MacBook Pro", "macbook-worker")
    return h.db.conversation_for(AUTH, thread, "macbook", "MacBook Pro", "macbook-worker")


# ---- Item A: dev ------------------------------------------------------------------------------------


def test_dev_task_interrupted_at_worktree_resumes_on_its_own(tmp_path):
    """The 13852 case: a dev run cut off right after its `worktree` checkpoint by an install."""
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(
        conv["conversation_id"], "fix the readme", "macbook-worker", kind="dev", project=SANDBOX
    )
    mac = register(h, MACBOOK_TOKEN, {"chat": True, "dev": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    assert lease["task_id"] == tid and "resumed_after_restart" not in lease
    restart(h, mac)
    assert replay(mac, running(lease, "worktree")) == ["resumed"]
    t = h.db.task(tid)
    assert t["status"] == "queued" and t["needs_attention"] == 0 and needs_you(h, tid) == []
    assert h.db.execution(lease["execution_id"])["error"].startswith(resume.RESUMED_MARK)
    ops = [
        r["operation"]
        for r in h.db.query("SELECT operation FROM audit_event WHERE entity=?", (f"task:{tid}",))
    ]
    assert "task.resumed" in ops and "task.attention" not in ops
    again = mac.post("/v1/lease/next").json()["task"]
    # same task, same branch (so the same worktree), no new approval, the brief says to continue
    assert again["task_id"] == tid and again["fencing_token"] == 2 and again["branch"] == lease["branch"]
    assert again["resumed_after_restart"] == {"checkpoint": "worktree"}
    assert again["prompt"] == "fix the readme"  # the commit title comes from it: untouched
    brief = runner_dev.system_brief(again, "MacBook agent Inky")
    assert "cut off by a restart" in brief and "git status" in brief
    assert "cut off by a restart" not in runner_dev.system_brief(lease, "MacBook agent Inky")


def test_review_task_resumes_too(tmp_path):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(
        conv["conversation_id"],
        "review",
        "macbook-worker",
        kind="review",
        project=SANDBOX,
        branch="task/0001-x",
        review_sha="a" * 40,
        exclude_agent="mini-worker",
    )
    mac = register(h, MACBOOK_TOKEN, {"chat": True, "review": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    assert lease["task_id"] == tid
    restart(h, mac)
    assert replay(mac, running(lease, "review_worktree", "tests")) == ["resumed"]
    assert h.db.task(tid)["status"] == "queued"


# ---- Item A: unsafe cases still ask -----------------------------------------------------------------


def _ask_row(h, tid, eid, conv_id, **kw):
    row = {
        "task_id": tid,
        "execution_id": eid,
        "conversation_id": conv_id,
        "agent_id": "macbook-worker",
        "caller": "inky",
        "kind": "approval",
        "question": "Send this text to Ana?",
        "payload_hash": "h",
        "status": "answered",
        "answer_choice": "approve",
        "action": json.dumps({"summary": "Text Ana", "text": "hi"}),
        "created_at": h.db.now(),
        "expires_at": h.db.now(),
    }
    row.update(kw)
    cols = ",".join(row)
    h.db.conn.execute(
        f"INSERT INTO ask_request ({cols}) VALUES ({','.join('?' * len(row))})", tuple(row.values())
    )


@pytest.mark.parametrize("effect", ["approved_action", "send_used", "mail_action"])
def test_run_with_a_recorded_external_side_effect_still_asks(tmp_path, effect):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "text Ana that I am late", "macbook-worker")
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    eid = lease["execution_id"]
    if effect == "approved_action":  # his Approve was being carried out by this very run
        _ask_row(h, tid, None, conv["conversation_id"], resumed_execution_id=eid)
    elif effect == "send_used":
        _ask_row(
            h, tid, None, conv["conversation_id"], status="resumed", send_hash="x", send_used_at=h.db.now()
        )
    else:
        now = h.db.now()
        h.db.conn.execute(
            "INSERT INTO mail_action (caller, scope, owner, person, action, task_id, outcome, created_at,"
            " updated_at) VALUES ('inky','personal:owner','owner','owner','junk',?, 'done', ?, ?)",
            (tid, now, now),
        )
    restart(h, mac)
    assert replay(mac, running(lease)) == ["attention"]
    t = h.db.task(tid)
    assert t["status"] == "reconciling" and t["needs_attention"] == 1
    told = needs_you(h, tid)
    assert len(told) == 1
    text = told[0]
    assert "did not run it again" in text and "“text Ana that I am late”" in text
    assert text.count("text Ana that I am late") == 1  # 0143e: the task is named once
    assert {
        "approved_action": "something you approved (Text Ana)",
        "send_used": "may already have gone out",
        "mail_action": "mail action (junk)",
    }[effect] in text
    assert f"{tid}" not in text.replace("🐬", "")  # no task number in the visible text
    assert mac.post("/v1/lease/next").json()["task"] is None  # not rerun


def test_side_effects_before_the_interrupted_run_do_not_count(tmp_path):
    """A send used by an EARLIER run of the task (before this lease) is not this run's doing."""
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "hello", "macbook-worker")
    _ask_row(h, tid, None, conv["conversation_id"], status="resumed", send_hash="x", send_used_at=h.db.now())
    h.clock.advance(5)
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    restart(h, mac)
    assert replay(mac, running(lease)) == ["resumed"]


def test_live_process_and_engine_steps_still_ask(tmp_path):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "long one", "macbook-worker")
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    lease = mac.post("/v1/lease/next").json()["task"]
    restart(h, mac)
    assert replay(mac, running(lease, pid_alive=True)) == ["attention"]
    assert "may still be going" in needs_you(h, tid)[0]
    t = dict(h.db.task(tid))
    for kind, cap, cls in (
        ("chat", "engine_email", None),
        ("chat", "chat", "engine_act"),
        ("plan", "plan", None),
    ):
        t.update(kind=kind, required_capability=cap, capability_class=cls)
        assert resume.resumable_kind(t) is False
    t.update(kind="chat", required_capability="chat", capability_class=None)
    assert resume.resumable_kind(t) is True


def test_maintenance_attention_text_is_plain(tmp_path):
    h = Harness(tmp_path)
    conv = mac_conv(h)
    tid = h.db.create_task(conv["conversation_id"], "for the macbook", "macbook-worker")
    mac = register(h, MACBOOK_TOKEN, {"chat": True})
    mac.post("/v1/lease/next")
    h.clock.advance(h.cfg.heartbeat_timeout_s + 1)
    h.service.maintenance()
    h.clock.advance(h.cfg.reconcile_attention_s + 60)
    h.service.maintenance()
    (text,) = needs_you(h, tid)
    assert "picks the work up again by itself" in text and "(task" not in text and f"/retry {tid}" not in text


# ---- Item A + C: the chat lane ----------------------------------------------------------------------


def test_chat_turn_on_the_lane_resumes_in_its_session(tmp_path, sw):  # noqa: F811
    h = Harness(tmp_path)
    app = _app(h)
    _register(app, MINI_TOKEN)
    chat = _register(app, CHAT_TOKEN)
    cid = _conv(h, 7)
    now = h.db.now()
    h.db.conn.execute(
        "INSERT INTO session (session_id, conversation_id, agent_id, status, started_at, last_used_at)"
        " VALUES ('sess-1', ?, 'mini-worker', 'active', ?, ?)",
        (cid, now, now),
    )
    tid = h.db.create_task(cid, "what is on my calendar", "mini-worker", lane="chat", priority=0)
    lease = _lease(chat)
    assert lease["task_id"] == tid and lease["agent_id"] == "mini-chat" and lease["session_id"] == "sess-1"
    restart(h, chat)
    assert replay(chat, running(lease)) == ["resumed"]
    again = _lease(chat)
    assert again["task_id"] == tid and again["session_id"] == "sess-1"  # the same Claude session
    assert again["prompt"].startswith(resume.CHAT_NOTE) and again["prompt"].endswith("what is on my calendar")
    r = chat.post(
        f"/v1/executions/{again['execution_id']}/complete",
        json={
            "fencing_token": again["fencing_token"],
            "status": "completed",
            "result": "Two meetings.",
            "session_id": "sess-1",
        },
    )
    assert r.status_code == 200, r.text
    reply = [x["text"] for x in h.db.outbound() if x["task_id"] == tid and x["kind"] == "agent:mini-chat"]
    assert reply and reply[-1].startswith(registry.display("mini-worker") + ":")  # Shelly, not Pilot
    assert "Pilot" not in reply[-1]


def test_lane_agent_is_shown_as_its_host():
    """Item C root cause: agents.profile('mini-chat') was None, so every label fell back to Pilot."""
    assert registry.LANE_HOSTS == lanes.LANE_HOSTS
    shelly = registry.display("mini-worker")
    assert agent_label("mini-chat") == shelly
    assert says("mini-chat", "hi") == f"{shelly}: hi"
    assert registry.profile("mini-chat").agent_id == "mini-worker"
    assert registry.profile("nobody") is None and agent_label(None) == registry.coordinator().display


# ---- Item C: Rule 1, no model endpoints on the coordinator side --------------------------------------


def test_coordinator_side_names_no_model_endpoint():
    """Rule 1 (meaning 2): besides never starting a process (test_phase1_rule1.py), no module the
    coordinator imports talks to a model over HTTP: no Anthropic API, no Ollama generate/chat, no
    OpenAI-style completions, no Agent SDK."""
    import re

    from test_phase1_rule1 import REACHABLE

    pat = re.compile(
        r"api\.anthropic\.com|/api/generate|/api/chat\b|/v1/messages\b|/v1/chat/completions|/v1/completions"
        r"|claude_agent_sdk|^\s*(import|from)\s+(anthropic|openai|ollama|mlx_lm)\b",
        re.M,
    )
    bad = [mod for mod, f in REACHABLE.items() if pat.search(f.read_text())]
    assert not bad, f"coordinator-side modules that name a model endpoint: {bad}"


# ---- Item E: a dev task's base is the gateway's main --------------------------------------------------


def _git(*args, cwd, env):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    """A 'gateway' repo with main and an unmerged task branch; the worker's bare clone of it with
    origin/* refs (what ensure_clone leaves after its fetch). ensure_clone is replaced by that fetch."""
    (tmp_path / "g.cfg").write_text("[user]\n\tname = t\n\temail = t@example.invalid\n")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "g.cfg"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    src = tmp_path / "src"
    src.mkdir()
    _git("init", "-q", "-b", "main", cwd=src, env=env)
    (src / "a.txt").write_text("a\n")
    _git("add", "a.txt", cwd=src, env=env)
    _git("commit", "-q", "-m", "init", cwd=src, env=env)
    _git("checkout", "-q", "-b", "task/0005-other", cwd=src, env=env)
    (src / "b.txt").write_text("unmerged\n")
    _git("add", "b.txt", cwd=src, env=env)
    _git("commit", "-q", "-m", "other work", cwd=src, env=env)
    _git("checkout", "-q", "main", cwd=src, env=env)
    (src / "a.txt").write_text("a2\n")
    _git("commit", "-q", "-am", "main moves on", cwd=src, env=env)
    cfg = WorkerConfig(dev_root=tmp_path / "dev")
    repo = cfg.dev_root / "proj" / "repo.git"
    repo.parent.mkdir(parents=True)
    _git("clone", "-q", "--bare", str(src), str(repo), cwd=tmp_path, env=env)
    _git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=repo, env=env)

    def fetch(_cfg, _project, e):
        _git("fetch", "-q", "--prune", "origin", cwd=repo, env=e)
        return repo

    monkeypatch.setattr(runner_dev, "ensure_clone", fetch)
    return cfg, src, env


def _dev_task(task_id, branch, origin=None):
    t = {
        "task_id": task_id,
        "branch": branch,
        "project": {"name": "proj", "gateway_repo": "proj", "default_branch": "main"},
    }
    if origin is not None:
        t["origin_task_id"] = origin
    return t


def test_new_dev_task_branches_from_gateway_main_never_another_task_branch(gateway):
    cfg, src, env = gateway
    main_head = _git("rev-parse", "main", cwd=src, env=env).strip()
    other = _git("rev-parse", "task/0005-other", cwd=src, env=env).strip()
    wt, base = runner_dev.prepare_worktree(cfg, _dev_task(7, "task/0007-new"), env)
    assert base == main_head and _git("rev-parse", "HEAD", cwd=wt, env=env).strip() == main_head
    assert not (wt / "b.txt").exists()  # nothing of the unmerged branch
    anc = subprocess.run(["git", "merge-base", "--is-ancestor", other, "HEAD"], cwd=wt, env=env)
    assert anc.returncode == 1  # the unmerged branch's commit is not in the new task's history
    # a task never gets another task's branch unless it is that branch's follow-up
    with pytest.raises(runner_dev.DevError, match="does not belong"):
        runner_dev.prepare_worktree(cfg, _dev_task(8, "task/0005-other"), env)
    # the follow-up of task 5 continues task 5's branch (its tip on the gateway)
    wt5, _ = runner_dev.prepare_worktree(cfg, _dev_task(9, "task/0005-other", origin=5), env)
    assert _git("rev-parse", "HEAD", cwd=wt5, env=env).strip() == other and (wt5 / "b.txt").exists()


def test_main_moving_later_is_picked_up_by_the_next_task_and_a_resume_keeps_its_work(gateway):
    cfg, src, env = gateway
    wt, base = runner_dev.prepare_worktree(cfg, _dev_task(7, "task/0007-new"), env)
    (wt / "work.txt").write_text("half done\n")  # the interrupted run's uncommitted work
    (src / "c.txt").write_text("c\n")
    _git("add", "c.txt", cwd=src, env=env)
    _git("commit", "-q", "-m", "merged meanwhile", cwd=src, env=env)
    new_main = _git("rev-parse", "main", cwd=src, env=env).strip()
    # the resumed run (same task) reuses its worktree: the work is still there, same base
    wt_again, base_again = runner_dev.prepare_worktree(cfg, _dev_task(7, "task/0007-new"), env)
    assert wt_again == wt and (wt / "work.txt").read_text() == "half done\n" and base_again == base
    # a new task starts from the new main
    _, base8 = runner_dev.prepare_worktree(cfg, _dev_task(8, "task/0008-next"), env)
    assert base8 == new_main


def test_browser_guard_allows_tmp_homes_under_home(tmp_path):
    """Item E: the conftest guard refuses only the real Agent Harbor homes, not a temp test home
    that happens to live under $HOME (TMPDIR of a dev task on the mini)."""
    from agent_harbor.browser import driver

    assert driver.chromium_present(Path.home() / "agent-harbor" / "browsers") is None
    app = tmp_path / "browsers" / "chromium-1" / "chrome-mac" / "Chromium.app"
    app.mkdir(parents=True)
    assert driver.chromium_present(tmp_path / "browsers") == app
