"""Phase 4: shared project memory and multi-agent collaboration.

Offline: fake claude, temp dirs, local git repos (identity from GIT_AUTHOR_*/GIT_COMMITTER_* env,
never `git config` outside a temp repo), the real coordinator API over TestClient and, for the
dev/review flows, the Phase 3 World (local gateway with harbor-shell, hooks and harbor-merge).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from pathlib import Path

import pytest
from conftest import git
from phase1_helpers import AUTH, MACBOOK_TOKEN, MINI_TOKEN, Harness
from test_phase3_review_merge import REPO, World, run_to_review

from agent_harbor.coordinator.collab import InvalidChildren, validate_children
from agent_harbor.worker import runner_claude, runner_review
from agent_harbor.worker.context import build_context, referenced_paths, sha256
from agent_harbor.worker.daemon import WorkerDaemon

GIT_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith(("HARBOR_", "GIT_"))},
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def project_clone(tmp: Path, name: str, files: dict[str, str], branch_files: dict[str, str] | None = None):
    """A bare clone shaped like the worker's (refs/remotes/origin/*). Returns (clone, main sha)."""
    src = tmp / f"{name}-src"
    git("init", "-q", "-b", "main", str(src), env=GIT_ENV)
    for path, text in files.items():
        (src / path).parent.mkdir(parents=True, exist_ok=True)
        (src / path).write_text(text)
    git("add", "-A", cwd=src, env=GIT_ENV)
    git("commit", "-q", "-m", "init", cwd=src, env=GIT_ENV)
    main = git("rev-parse", "HEAD", cwd=src, env=GIT_ENV).stdout.strip()
    if branch_files:
        git("checkout", "-q", "-b", "task/0001-x", cwd=src, env=GIT_ENV)
        for path, text in branch_files.items():
            (src / path).write_text(text)
        git("commit", "-q", "-am", "branch", cwd=src, env=GIT_ENV)
        git("checkout", "-q", "main", cwd=src, env=GIT_ENV)
    clone = tmp / f"{name}.git"
    git("clone", "-q", "--bare", str(src), str(clone), env=GIT_ENV)
    git("-C", str(clone), "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", env=GIT_ENV)
    git("-C", str(clone), "fetch", "-q", "origin", env=GIT_ENV)
    return clone, main


def lease_ctx(conv=3, summary=None, deps=(), handoffs=(), recent=()):
    return {
        "conversation_id": conv,
        "summary": summary,
        "recent_messages": list(recent),
        "dependency_results": list(deps),
        "handoffs": list(handoffs),
    }


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
    for k in ("FAKE_CLAUDE_VERSION", "FAKE_PLAN", "FAKE_CLAUDE_TURNS", "FAKE_CLAUDE_INPUT"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path / "calls.jsonl"


def calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(x)["argv"] for x in log.read_text().splitlines() if '"-p"' in x]


_TURN_END = "[end of turn context]"


def system_prompt(argv: list[str]) -> str:
    """What the model gets besides his message: the appended system prompt (v1) or, for a v2 chat
    turn (task 0131, production default), the system prompt plus the turn-context block on stdin
    (summary, dependency results and handoffs moved there)."""
    if "--append-system-prompt" in argv:
        return argv[argv.index("--append-system-prompt") + 1]
    p = argv[argv.index("-p") + 1]
    turn = p.split(_TURN_END, 1)[0] if _TURN_END in p else ""
    return argv[argv.index("--system-prompt") + 1] + "\n" + turn


def prompt_of(argv: list[str]) -> str:
    p = argv[argv.index("-p") + 1]
    return p.split(_TURN_END, 1)[1].lstrip("\n") if _TURN_END in p else p


def daemon(h: Harness, token: str, name: str) -> WorkerDaemon:
    state = h.tmp / f"w-{name}"
    cfg = h.worker_cfg(workspaces_root=state / "conversations", journal_path=state / "journal.sqlite")
    d = WorkerDaemon(cfg, h.client(token))
    d.register()
    return d


# ---- context builder ------------------------------------------------------------------------------


def test_context_builder_respects_budget_and_scope(tmp_path):
    decisions = "# Decisions\n" + "\n".join(f"- D{i}: alpha decision {i}, reason {i}" for i in range(300))
    clone, main = project_clone(
        tmp_path,
        "alpha",
        {
            "DECISIONS.md": decisions,
            "CONTEXT.md": "alpha context\n",
            "docs/ref.md": "alpha referenced file\n",
        },
        branch_files={"DECISIONS.md": "UNREVIEWED decision on a task branch\n"},
    )
    prompt = "do it; see @docs/ref.md, @../beta/DECISIONS.md, @/etc/passwd, @.git/config and ask @mini"
    assert referenced_paths(prompt) == ["docs/ref.md"]
    task = {
        "task_id": 7,
        "prompt": prompt,
        "project": {"name": "alpha", "default_branch": "main"},
        "context": lease_ctx(summary={"summary_id": 4, "text": "S" * 10_000, "from_session_id": "s"}),
    }
    # small budget: the brief first, then the summary (truncated); the project files no longer fit
    small = build_context(task, budget_chars=5_000, repo=clone, env=GIT_ENV)
    kinds = [p["source_kind"] for p in small.provenance]
    assert kinds[:2] == ["task_brief", "summary"]
    used = sum(p["bytes_used"] for p in small.provenance)
    assert used <= 5_000 + 100  # plus the truncation note
    by = {p["source_kind"]: p for p in small.provenance}
    assert by["summary"]["truncated"] and by["summary"]["source_ref"] == "summary:4"
    assert by["decisions_file"]["bytes_used"] == 0 and by["decisions_file"]["truncated"]
    assert "alpha decision 299" not in small.text
    # large budget: everything, at the main revision, with provenance; never the task branch
    big = build_context(task, budget_chars=200_000, repo=clone, env=GIT_ENV)
    by = {p["source_kind"]: p for p in big.provenance}
    assert by["decisions_file"] == {
        "source_kind": "decisions_file",
        "source_ref": "DECISIONS.md",
        "project": "alpha",
        "revision": main,
        "content_sha256": sha256(decisions),
        "bytes_used": len(decisions.encode()),
        "truncated": False,
    }
    assert by["context_file"]["revision"] == main and by["referenced_file"]["source_ref"] == "docs/ref.md"
    assert "alpha decision 299" in big.text and "alpha referenced file" in big.text
    assert "UNREVIEWED" not in big.text  # only merged (reviewed) text becomes context
    assert big.revision == main
    assert [d["path"] for d in big.documents] == ["DECISIONS.md", "CONTEXT.md"]
    # without the project's own clone no project file is read at all
    none = build_context(task, budget_chars=200_000)
    assert {p["source_kind"] for p in none.provenance} == {"task_brief", "summary"}


def test_no_cross_project_leakage(tmp_path, fake_env):
    """Two projects and two topics: each run sees only its own conversation and its own project."""
    alpha, _ = project_clone(tmp_path, "alpha", {"DECISIONS.md": "ALPHA-DECISION\n"})
    beta, _ = project_clone(tmp_path, "beta", {"DECISIONS.md": "BETA-DECISION\n"})
    for repo, mine, other in ((alpha, "ALPHA", "BETA"), (beta, "BETA", "ALPHA")):
        name = mine.lower()
        t = {
            "task_id": 1,
            "prompt": f"see @DECISIONS.md and @../{other.lower()}.git/DECISIONS.md",
            "project": {"name": name, "default_branch": "main"},
            "context": lease_ctx(),
        }
        ctx = build_context(t, budget_chars=50_000, repo=repo, env=GIT_ENV)
        assert f"{mine}-DECISION" in ctx.text and f"{other}-DECISION" not in ctx.text
        assert {p["project"] for p in ctx.provenance if p["project"]} == {name}

    # topics: summaries and messages of one conversation never reach another's run
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    mini = daemon(h, MINI_TOKEN, "mini")
    asyncio.run(h.send("first question", thread_id=threads["mac_mini"]))
    asyncio.run(h.send("second question", thread_id=threads["all_agents"]))
    c1 = h.db.task(1)["conversation_id"]
    c2 = h.db.task(2)["conversation_id"]
    assert c1 != c2
    with h.db.tx() as c:
        for conv, mark in ((c1, "MINI-TOPIC-SUMMARY"), (c2, "ALL-AGENTS-SUMMARY")):
            c.execute(
                "INSERT INTO conversation_summary (conversation_id, agent_id, from_session_id, summary,"
                " created_at) VALUES (?, 'mini-worker', 'old', ?, ?)",
                (conv, mark, h.db.now()),
            )
    for _ in range(2):
        assert mini.run_once()["status"] == "completed"
    argvs = calls(fake_env)
    assert len(argvs) == 2
    one, two = (system_prompt(a) for a in argvs)
    assert "MINI-TOPIC-SUMMARY" in one and "ALL-AGENTS-SUMMARY" not in one and "second question" not in one
    # All Agents is the general topic: with chat_prompt_v2 (task 0131, production default) its turn
    # lists other topics' latest lines on purpose ("other chats"), never their summaries
    assert "ALL-AGENTS-SUMMARY" in two and "MINI-TOPIC-SUMMARY" not in two
    # provenance per execution names its own conversation's summary only
    for tid, conv in ((1, c1), (2, c2)):
        (ex,) = h.db.executions_for_task(tid)
        rows = h.db.provenance_for(ex["execution_id"])
        assert {r["conversation_id"] for r in rows} == {conv}
        sid = h.db.latest_summary(conv)["summary_id"]
        assert [r["source_ref"] for r in rows if r["source_kind"] == "summary"] == [f"summary:{sid}"]
    # a worker cannot attribute context to another project than the task's
    n = h.db.record_context_report(
        1,
        1,
        c1,
        "mini-worker",
        None,
        {"provenance": [{"source_kind": "decisions_file", "source_ref": "DECISIONS.md", "project": "beta"}]},
    )
    assert n == 0
    assert h.db.one("SELECT COUNT(*) AS n FROM audit_event WHERE operation='context.provenance'")["n"] == 1


def test_provenance_recorded_for_context_files(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    (world.gw.work / "DECISIONS.md").write_text("# Decisions\n- 2026-10-26: use SQLite for the sandbox\n")
    (world.gw.work / "CONTEXT.md").write_text("# Context\nThe sandbox is a test project.\n")
    git("add", "-A", cwd=world.gw.work)
    git("commit", "-q", "-m", "project memory", cwd=world.gw.work)
    assert world.gw.push("main", agent="coordinator").returncode == 0
    main = world.main()
    author, _reviewer, sha = run_to_review(world, "please edit DECISIONS.md")
    (call,) = [c for c in world.calls() if "--json-schema" not in c["argv"]]
    brief = system_prompt(call["argv"])
    assert "use SQLite for the sandbox" in brief and f"DECISIONS.md at main {main[:12]}" in brief
    assert "record it in DECISIONS.md" in brief
    (ex,) = world.h.db.executions_for_task(1)
    rows = {r["source_kind"]: r for r in world.h.db.provenance_for(ex["execution_id"])}
    assert rows["decisions_file"]["revision"] == main and rows["decisions_file"]["project"] == REPO
    assert rows["context_file"]["revision"] == main and rows["task_brief"]["source_ref"] == "task:1"
    doc = world.h.db.one("SELECT * FROM project_document WHERE path='DECISIONS.md'")
    assert doc["revision"] == main and "use SQLite" in doc["content"] and doc["reported_by"] == "coordinator"
    assert world.h.db.project(REPO)["context_revision"] == main
    # the task branch edited DECISIONS.md: a later task still reads main until that is merged
    world.dev("please edit docs/other.md")
    assert author.run_once()["status"] == "completed"
    last = [c for c in world.calls() if "--json-schema" not in c["argv"]][-1]
    assert "edited by fake claude" not in system_prompt(last["argv"])


# ---- summary rollover -------------------------------------------------------------------------------


def test_rollover_keeps_old_session_ids(tmp_path, fake_env, monkeypatch):
    h = Harness(tmp_path)
    h.service.cfg = dataclasses.replace(h.cfg, rollover_turns=3, rollover_tokens=100_000)
    threads = asyncio.run(h.start())
    mini = daemon(h, MINI_TOKEN, "mini")
    monkeypatch.setenv("FAKE_CLAUDE_TURNS", "3")
    asyncio.run(h.send("we decided to use port 8740", thread_id=threads["mac_mini"]))
    assert mini.run_once()["status"] == "completed"
    conv = h.db.task(1)["conversation_id"]
    (s1,) = h.db.sessions(conv)
    assert s1["status"] == "active" and s1["turns_total"] == 3 and s1["needs_rollover"] == 1
    monkeypatch.setenv("FAKE_CLAUDE_TURNS", "1")
    asyncio.run(h.send("what port did we pick?", thread_id=threads["mac_mini"]))
    assert mini.run_once()["status"] == "completed", h.db.task(2)["error"]
    summarize, fresh = calls(fake_env)[1:]
    assert summarize[summarize.index("--resume") + 1] == s1["session_id"]
    assert prompt_of(summarize) == runner_claude.SUMMARY_PROMPT
    assert "--resume" not in fresh and prompt_of(fresh) == "what port did we pick?"
    assert "fake answer to: Summarize this conversation" in system_prompt(fresh)
    old, new = h.db.sessions(conv)
    assert old["session_id"] == s1["session_id"] and old["status"] == "retired"
    assert old["retired_reason"] == "rollover"
    assert new["status"] == "active" and new["previous_session_id"] == s1["session_id"]
    summ = h.db.latest_summary(conv)
    assert new["summary_id"] == summ["summary_id"] and summ["from_session_id"] == s1["session_id"]
    assert summ["agent_id"] == "mini-worker" and new["needs_rollover"] == 0
    (ex,) = h.db.executions_for_task(2)
    srcs = [r["source_ref"] for r in h.db.provenance_for(ex["execution_id"]) if r["source_kind"] == "summary"]
    assert srcs == [f"session:{s1['session_id']}"]
    # the next run resumes the NEW session; the old id stays on record
    monkeypatch.setenv("FAKE_CLAUDE_INPUT", "250000")  # the token threshold flags it this time
    asyncio.run(h.send("thanks", thread_id=threads["mac_mini"]))
    assert mini.run_once()["status"] == "completed"
    third = calls(fake_env)[-1]
    assert third[third.index("--resume") + 1] == new["session_id"]
    assert h.db.active_session(conv, "mini-worker")["needs_rollover"] == 1
    assert [s["session_id"] for s in h.db.sessions(conv)] == [s1["session_id"], new["session_id"]]
    text = h.service.context_text(AUTH, threads["mac_mini"])
    assert f"Earlier sessions (kept): {s1['session_id']}" in text and "Latest summary" in text


def test_rollover_summary_for_another_session_is_refused(tmp_path, fake_env):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    c = h.register(MINI_TOKEN)
    asyncio.run(h.send("hello", thread_id=threads["mac_mini"]))
    lease = c.post("/v1/lease/next").json()["task"]
    c.post(f"/v1/executions/{lease['execution_id']}/progress", json={"fencing_token": lease["fencing_token"]})
    r = c.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={
            "fencing_token": lease["fencing_token"],
            "status": "completed",
            "result": "hi",
            "session_id": "new-session",
            "summary": {"from_session_id": "someone-elses-session", "text": "INJECTED"},
        },
    )
    assert r.status_code == 200
    assert h.db.latest_summary(lease["conversation_id"]) is None


# ---- child tasks, dependencies, All Agents aggregation ------------------------------------------------


def test_child_task_dependency_graph(tmp_path, fake_env):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    mini = h.register(MINI_TOKEN)
    other = h.register(MACBOOK_TOKEN)
    asyncio.run(h.send("parent job", thread_id=threads["mac_mini"]))
    lease = mini.post("/v1/lease/next").json()["task"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    mini.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence})
    children = [
        {"key": "a", "prompt": "step a"},
        {"key": "b", "prompt": "step b", "depends_on": ["a"]},
        {"key": "c", "prompt": "step c", "depends_on": ["a", "b"]},
    ]
    body = {"execution_id": eid, "fencing_token": fence, "children": children}
    # only the current lease holder may spawn; cycles and unknown keys are refused
    assert other.post("/v1/tasks/1/children", json=body).status_code == 409
    assert mini.post("/v1/tasks/1/children", json=dict(body, fencing_token=fence + 1)).status_code == 409
    cyc = [{"key": "x", "prompt": "x", "depends_on": ["y"]}, {"key": "y", "prompt": "y", "depends_on": ["x"]}]
    assert mini.post("/v1/tasks/1/children", json=dict(body, children=cyc)).status_code == 422
    with pytest.raises(InvalidChildren):
        validate_children([{"key": "a", "prompt": "p", "depends_on": ["nope"]}], 6)
    with pytest.raises(InvalidChildren):
        validate_children([{"key": f"k{i}", "prompt": "p"} for i in range(7)], 6)
    r = mini.post("/v1/tasks/1/children", json=body)
    assert r.status_code == 200, r.text
    a, b, c = r.json()["children"]
    assert mini.post("/v1/tasks/1/children", json=body).json()["children"] == [a, b, c]  # idempotent
    st = {t: h.db.task(t)["status"] for t in (a, b, c)}
    assert st == {a: "queued", b: "waiting_for_dependency", c: "waiting_for_dependency"}
    assert [d["task_id"] for d in h.db.dependencies_of(c)] == [a, b]
    assert all(h.db.task(t)["spawned_by"] == 1 for t in (a, b, c))

    def run(expect_tid: int, ok: bool = True) -> dict:
        ls = mini.post("/v1/lease/next").json()["task"]
        assert ls["task_id"] == expect_tid
        mini.post(
            f"/v1/executions/{ls['execution_id']}/progress", json={"fencing_token": ls["fencing_token"]}
        )
        rr = mini.post(
            f"/v1/executions/{ls['execution_id']}/complete",
            json={
                "fencing_token": ls["fencing_token"],
                "status": "completed" if ok else "failed",
                "result": f"result of {expect_tid}" if ok else None,
                "error": None if ok else "broke",
            },
        )
        assert rr.status_code == 200, rr.text
        return ls

    run(a)
    assert h.db.task(b)["status"] == "queued" and h.db.task(c)["status"] == "waiting_for_dependency"
    lb = run(b, ok=False)
    # b's lease carried a's result as structured context (scoped to the same conversation)
    assert lb["context"]["dependency_results"] == [
        {
            "task_id": a,
            "key": "a",
            "agent_id": "mini-worker",
            "status": "completed",
            "result": f"result of {a}",
        }
    ]
    assert h.db.task(c)["status"] == "failed" and "did not complete" in h.db.task(c)["error"]
    texts = [o["text"] for o in h.db.outbound()]
    assert not any("Combined answer" in t for t in texts)  # the parent is still running
    assert not [o for o in h.db.outbound() if o["task_id"] in (a, b, c)]  # no per-child replies
    rr = mini.post(
        f"/v1/executions/{eid}/complete",
        json={"fencing_token": fence, "status": "completed", "result": "parent ok"},
    )
    assert rr.status_code == 200
    combined = [o for o in h.db.outbound() if "Combined answer from 3 task(s)" in o["text"]]
    assert len(combined) == 1 and combined[0]["task_id"] == 1
    assert f"result of {a}" in combined[0]["text"] and "failed: broke" in combined[0]["text"]
    assert h.db.task(1)["status"] == "completed" and h.db.task(1)["aggregated_at"]
    results = h.db.agent_messages([a, b])
    assert [m["type"] for m in results] == ["result", "result"]
    assert any("did not complete" in o["text"] for o in h.db.outbound() if o["kind"] == "alert")
    # the agent-message API: participants only, and only with the task's current lease
    la = h.db.executions_for_task(a)[-1]
    old = {"execution_id": la["execution_id"], "fencing_token": la["fencing_token"]}
    assert (
        mini.post(
            "/v1/agent-messages", json={"task_id": a, "type": "handoff", "payload": {"note": "see b"}, **old}
        ).status_code
        == 409  # a is completed: its finished lease cannot post any more
    )
    assert (
        other.post(
            "/v1/agent-messages", json={"task_id": a, "type": "note", "payload": {}, **old}
        ).status_code
        == 404
    )
    got = mini.get(f"/v1/tasks/{a}/agent-messages").json()["messages"]
    assert {m["type"] for m in got} == {"result"}
    assert other.get(f"/v1/tasks/{a}/agent-messages").status_code == 404


def test_all_agents_aggregation(tmp_path, fake_env):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    mini, mac = daemon(h, MINI_TOKEN, "mini"), daemon(h, MACBOOK_TOKEN, "mac")
    asyncio.run(h.send("@all how much disk is free?", thread_id=threads["all_agents"]))
    plan = h.db.task(1)
    assert plan["kind"] == "plan" and plan["prompt"] == "how much disk is free?"
    assert mini.run_once()["status"] == "completed"
    (plan_call,) = calls(fake_env)
    assert '"subtasks"' in plan_call[plan_call.index("--json-schema") + 1]
    kids = h.db.children_of(1)
    assert [(k["child_key"], k["target_agent"]) for k in kids] == [
        ("mini", "mini-worker"),
        ("macbook", "macbook-worker"),
    ]
    assert h.db.task(1)["status"] == "waiting_for_dependency"
    assert mini.run_once()["status"] == "completed"
    assert mac.run_once()["status"] == "completed"
    topic = [o for o in h.db.outbound() if o["message_thread_id"] == threads["all_agents"]]
    combined = [o for o in topic if "Combined answer" in o["text"]]
    assert len(combined) == 1
    text = combined[0]["text"]
    assert "fake answer to: mini part of: how much disk is free?" in text
    assert "fake answer to: macbook part of: how much disk is free?" in text
    assert "— 🐢 Shelly:" in text and "— 🐙 Inky:" in text and "0002" not in text  # WP3: no numbers
    assert not [o for o in topic if o["task_id"] in (2, 3)]  # children never reply on their own
    assert any(o["text"].startswith("🐢 Shelly: Planned 2 task(s)") for o in topic)
    assert h.db.task(1)["status"] == "completed"
    assert all(h.db.task(t)["spawned_by"] == 1 and h.db.task(t)["status"] == "completed" for t in (2, 3))
    types = [m["type"] for m in h.db.agent_messages([1, 2, 3])]
    assert types == ["plan", "result", "result"]
    # one combined reply only, even if maintenance or a late hook looks again
    assert not h.service.collab.maybe_aggregate(1)
    assert "child of 0001" in h.service.task_text("2 full")


def test_all_agents_plan_dependency_passes_result_and_fallback(tmp_path, fake_env, monkeypatch):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    mini = daemon(h, MINI_TOKEN, "mini")
    monkeypatch.setenv(
        "FAKE_PLAN",
        json.dumps(
            {
                "summary": "two steps",
                "subtasks": [
                    {"key": "find", "worker": "mini-worker", "prompt": "find the log", "depends_on": []},
                    {"key": "read", "worker": "any", "prompt": "read what was found", "depends_on": ["find"]},
                ],
            }
        ),
    )
    asyncio.run(h.send("@all inspect the logs", thread_id=threads["all_agents"]))
    for _ in range(3):
        assert mini.run_once()["status"] == "completed"
    last = calls(fake_env)[-1]
    assert prompt_of(last) == "read what was found"
    assert "fake answer to: find the log" in system_prompt(last)  # the dependency's result, as context
    assert sum("Combined answer from 2" in o["text"] for o in h.db.outbound()) == 1
    # an unusable plan: the request still runs, as one child task, aggregated the same way
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"summary": "x", "subtasks": [{"key": "BAD KEY"}]}))
    asyncio.run(h.send("@all something else", thread_id=threads["all_agents"]))
    plan_id = max(t["task_id"] for t in h.db.query("SELECT task_id FROM task WHERE kind='plan'"))
    assert mini.run_once()["status"] == "failed"
    (kid,) = h.db.children_of(plan_id)
    assert kid["prompt"] == "something else"
    assert mini.run_once()["status"] == "completed"
    assert h.db.task(plan_id)["status"] == "completed"
    assert sum("Combined answer from 1" in o["text"] for o in h.db.outbound()) == 1
    # without @all, All Agents stays a single chat task
    asyncio.run(h.send("plain question", thread_id=threads["all_agents"]))
    assert h.db.query("SELECT kind FROM task ORDER BY task_id DESC LIMIT 1")[0]["kind"] == "chat"


# ---- search ---------------------------------------------------------------------------------------------


def test_search_by_commit_and_decision(tmp_path, fake_env):
    h = Harness(tmp_path)
    threads = asyncio.run(h.start())
    asyncio.run(h.send("fix the flaky backup test", thread_id=threads["mac_mini"]))
    sha = "ab12cd34" * 5
    with h.db.tx() as c:
        c.execute(
            "UPDATE task SET commit_sha=?, branch='task/0001-fix', updated_at=? WHERE task_id=1",
            (sha, h.db.now()),
        )
    tr = h.db.create_track(
        "agent-harbor-sandbox",
        "agent-harbor-sandbox",
        "task/0001-fix",
        "mini-worker",
        1,
        h.db.task(1)["conversation_id"],
        sha,
    )
    # a worker's copy of DECISIONS.md is ignored (audited); only the coordinator's read of the
    # authoritative main (harbor-merge project-docs) becomes project memory
    h.db.record_context_report(
        1,
        1,
        h.db.task(1)["conversation_id"],
        "mini-worker",
        "agent-harbor-sandbox",
        {"documents": [{"path": "DECISIONS.md", "revision": "e" * 40, "content": "- FORGED by a worker\n"}]},
    )
    assert "Nothing found" in h.service.search_text("FORGED")
    h.db.record_project_documents(
        "agent-harbor-sandbox",
        {
            "revision": "f" * 40,
            "documents": [
                {"path": "DECISIONS.md", "content": "- 2026-10-26: backups are encrypted with hdiutil\n"}
            ],
        },
    )
    origin_msg = h.db.one("SELECT telegram_message_id FROM message WHERE task_id=1 AND direction='in'")
    assert origin_msg is not None and origin_msg["telegram_message_id"]
    text = h.service.search_text(sha[:10])
    assert "(fts5)" in text
    assert "commit ab12cd34ab12" in text and "/task 1" in text
    assert f"Telegram msg {origin_msg['telegram_message_id']}" in text
    rows, _ = h.db.search(sha[:10])
    assert {r["doc_key"] for r in rows} >= {"commit:task:1", f"commit:track:{tr}"}
    dec = h.service.search_text("encrypted kind:decision")
    assert "decision ffffffffffff" in dec and "project agent-harbor-sandbox" in dec
    assert "Nothing found" in h.service.search_text("encrypted project:other")
    assert "Usage: /search" in h.service.search_text("  ")
    # updates are picked up incrementally (the task's result arrives later)
    with h.db.tx() as c:
        c.execute(
            "UPDATE task SET result='the backup used zstd', updated_at=? WHERE task_id=1", (h.db.now(),)
        )
    assert "/task 1" in h.service.search_text("zstd")
    # the /search command through the gateway, answered in the same topic
    assert asyncio.run(h.send(f"/search {sha[:12]}", thread_id=threads["alerts"])) == "processed"
    assert any("Results for: " + sha[:12] in o["text"] for o in h.db.outbound())
    # without FTS5 the same search runs on LIKE
    h.db._fts5 = False
    assert "(like)" in h.service.search_text(sha[:10]) and "/task 1" in h.service.search_text(sha[:10])
    assert "decision" in h.service.search_text("hdiutil")


# ---- review runner follow-up -------------------------------------------------------------------------


def test_review_prompt_says_no_edits_and_names_the_test_command():
    task = {
        "review": {"sha": "a" * 40, "author_agent": "macbook-worker"},
        "branch": "task/0001-x",
        "project": {"name": "p", "test_command": "uv run pytest -q", "default_branch": "main"},
    }
    brief = runner_review.system_brief(task, "Mac mini Agent", True, 0)
    # the Bash allowlist rule went with the sandbox (2026-10-26); the reviewer must not edit
    assert "Do not edit files, commit or push" in brief and "`uv run pytest -q`" in brief


@pytest.mark.parametrize(
    "env, reason",
    [
        ({"FAKE_REVIEW_DENIALS": "2"}, "2 of the reviewer's tool call(s) were denied"),
        ({"FAKE_REVIEW_EMPTY": "1"}, "returned no valid JSON verdict"),
    ],
)
def test_denied_or_empty_review_is_request_changes(tmp_path, monkeypatch, env, reason):
    world = World(tmp_path, monkeypatch)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    _author, reviewer, sha = run_to_review(world)
    assert reviewer.run_once()["status"] == "completed", world.h.db.task(2)["error"]
    rep = world.h.db.review_report_for_task(2)
    assert rep["verdict"] == "request_changes" and rep["sha"] == sha
    findings = json.loads(rep["findings"])
    assert findings[0]["severity"] == "blocker" and reason in findings[0]["message"]
    assert rep["review_branch_pushed"] == 0
    assert world.tip("refs/heads/review/0001-please-edit-docs-notes-md") is None
    world.h.service.advance_pipeline()
    assert world.track()["state"] == "changes_requested" and world.main() == world.main0
