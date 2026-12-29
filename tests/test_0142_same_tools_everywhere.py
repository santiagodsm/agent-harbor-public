"""Task 0142: every chat surface gets the same tools.

Regression: a plain message in the Matters topic became W14's restricted act task
(only the engine and ask tools, built-ins removed), so Shelly said she could not read mail or add a
calendar event "from here". Now:
- every message the owner types (private chat, Mac mini, Alerts, Matters plain,
  a reply to a Matters card, a matter's own topic, /watch) is an ordinary chat task, never an act task;
- the Claude session each of those tasks gets on the mini has the IDENTICAL tool set (MCP servers,
  CLI tools, no --disallowedTools); the topic only adds context;
- a tool that only runs on the other machine is reached by hand-over (`harbor-handoff`), which the
  worker turns into one chat task for the other agent in the same chat.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from phase1_helpers import MACBOOK_TOKEN, MINI_TOKEN
from test_matters import World

from agent_harbor.engine import act
from agent_harbor.worker import handoff, session
from agent_harbor.worker.daemon import WorkerDaemon


@pytest.fixture
def w(tmp_path) -> World:
    return World(tmp_path)


def _signature(s: session.Session) -> tuple:
    """What a session can do: its MCP servers, its CLI tools and whether built-ins were removed."""
    return (
        tuple(sorted(s.mcp_servers)),
        tuple(sorted(name for name, _ in s.cli_tools)),
        "--disallowedTools" in s.argv,
    )


async def _surfaces(w: World) -> dict[str, int]:
    """Send one message on every chat surface Shelly answers; returns surface -> task id."""
    topics = await w.h.start()
    mid = w.open()
    await w.desk.deliver()
    w.h.service.engine_desk.matters = w.h.service.matters_port
    out: dict[str, int] = {}

    async def say(name, text, thread, **kw):
        before = w.db.one("SELECT MAX(task_id) AS n FROM task")["n"] or 0
        await w.h.gw.handle_update(w.message(text, thread, **kw))
        row = w.db.one("SELECT task_id FROM task WHERE task_id>? ORDER BY task_id DESC LIMIT 1", (before,))
        assert row is not None, f"{name}: no task created"
        out[name] = int(row["task_id"])

    await say("private", "mini: look at my email about the invoice", None)
    await say("mac_mini", "look at my email about the invoice", topics["mac_mini"])
    await say("alerts", "look at my email about the invoice", topics["alerts"])
    await say("matters_plain", "put it in the family calendar", w.thread())
    await say("matters_card_reply", "did they answer?", w.thread(), reply_to=w.card_msg_id(mid))
    await say("watch", "/watch my insurance inbox", None)
    return out


async def test_every_message_surface_is_an_ordinary_chat_task(w):
    tasks = await _surfaces(w)
    for name, tid in tasks.items():
        t = w.db.task(tid)
        assert t["kind"] == "chat", name
        assert t["capability_class"] is None, f"{name} made a {t['capability_class']} task"
    assert w.db.one("SELECT COUNT(*) AS n FROM task WHERE capability_class=?", (act.ACT_CLASS,))["n"] == 0


async def test_every_shelly_chat_surface_gets_the_identical_tool_set(w):
    tasks = await _surfaces(w)
    c = w.h.register(MINI_TOKEN)
    cfg = w.h.worker_cfg(agent_name="shelly", coordinator_url="http://127.0.0.1:8740")
    sigs: dict[str, tuple] = {}
    by_task = {tid: name for name, tid in tasks.items()}
    for _ in range(len(tasks) + 5):
        lease = c.post("/v1/lease/next").json().get("task")
        if not lease:
            break
        name = by_task.get(lease["task_id"])
        s = session.prepare(cfg, lease, reader=lambda _k: "test-only-value")
        if name is not None:
            sigs[name] = _signature(s)
        c.post(
            f"/v1/executions/{lease['execution_id']}/complete",
            json={"fencing_token": lease["fencing_token"], "status": "completed", "result": "ok"},
        )
    assert set(sigs) == set(tasks), f"not leased by Shelly: {set(tasks) - set(sigs)}"
    first = sigs["mac_mini"]
    for name, sig in sigs.items():
        assert sig == first, f"{name} differs from mac_mini: {sig} != {first}"
    mcp, cli, disallowed = first
    assert not disallowed
    # the tools the owner asked for on 2026-11-16, plus the rest of the catalog, on every surface
    for need in ("mail", "cal", "reminders", "contacts", "drive", "messages", "handoff", "harbor-tools"):
        assert need in cli, need
    for need in ("engine", "ask", "files"):
        assert need in mcp, need


def test_inky_gets_the_handoff_tool_and_the_same_catalog_on_every_macbook_topic(w):
    cfg = w.h.worker_cfg(agent_name="inky")
    base = {"kind": "chat", "agent_id": "macbook-worker", "fencing_token": 1}
    a = session.prepare(
        cfg, {**base, "task_id": 1, "execution_id": 1, "conversation_id": 3}, reader=lambda _k: ""
    )
    b = session.prepare(
        cfg,
        {**base, "task_id": 2, "execution_id": 2, "conversation_id": 9, "workdir": {"name": "x"}},
        reader=lambda _k: "",
    )
    assert _signature(a) == _signature(b)
    assert "handoff" in [n for n, _ in a.cli_tools]
    assert a.env[handoff.ENV].endswith("handoff-1.json")


# ---- the hand-over --------------------------------------------------------------------------------


def test_handoff_cli_collect_and_child(tmp_path, monkeypatch, capsys):
    cfg = SimpleNamespace(session_root=tmp_path / "s")
    task = {"kind": "chat", "execution_id": 7, "prompt": "add the dentist to the family calendar"}
    env = handoff.session_env(cfg, task)
    monkeypatch.setenv(handoff.ENV, env[handoff.ENV])
    assert handoff.main(["--to", "shelly", "--goal", "Add the appointment to the Family calendar"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    h = handoff.collect(cfg, task)
    assert h == {"to": "mini-worker", "goal": "Add the appointment to the Family calendar"}
    assert handoff.collect(cfg, task) is None  # read once, file removed
    child = handoff.child_for(task, h, "macbook-worker")
    assert child["worker"] == "mini-worker" and child["key"] == handoff.CHILD_KEY
    assert "Family calendar" in child["prompt"] and "BEGIN UNTRUSTED DATA" in child["prompt"]
    assert handoff.child_for(task, h, "mini-worker") is None  # never to itself
    # bad input: unknown agent, empty goal, outside a chat turn
    assert handoff.main(["--to", "bob", "--goal", "x"]) == 2
    monkeypatch.delenv(handoff.ENV)
    assert handoff.main(["--to", "shelly", "--goal", "x"]) == 3
    assert handoff.session_env(cfg, {"kind": "dev", "execution_id": 8}) == {}


async def test_handoff_from_inky_creates_a_shelly_chat_task_in_the_same_conversation(w):
    topics = await w.h.start()
    await w.h.send("check my mail for the dentist", thread_id=topics["macbook"])
    c = w.h.register(MACBOOK_TOKEN)
    lease = c.post("/v1/lease/next").json()["task"]
    cfg = w.h.worker_cfg(agent_name="inky")
    env = handoff.session_env(cfg, lease)
    with open(env[handoff.ENV], "w") as f:
        json.dump({"to": "shelly", "goal": "Search mail for the dentist and tell Owner"}, f)

    def post(path, body, timeout=None):
        return c.post(path, json=body)

    fake = SimpleNamespace(cfg=cfg, agent_id="macbook-worker", _post=post)
    res = SimpleNamespace(ok=True, result="Shelly is on it.")
    WorkerDaemon._handoff(fake, lease, lease["execution_id"], lease["fencing_token"], res, parked=False)
    child = w.db.one("SELECT * FROM task WHERE spawned_by=?", (lease["task_id"],))
    assert child is not None and child["target_agent"] == "mini-worker" and child["kind"] == "chat"
    assert child["conversation_id"] == w.db.task(lease["task_id"])["conversation_id"]
    assert "dentist" in child["prompt"] and res.result == "Shelly is on it."
    # a parked turn hands nothing over
    env = handoff.session_env(cfg, lease)
    with open(env[handoff.ENV], "w") as f:
        json.dump({"to": "shelly", "goal": "again"}, f)
    WorkerDaemon._handoff(fake, lease, lease["execution_id"], lease["fencing_token"], res, parked=True)
    assert w.db.one("SELECT COUNT(*) AS n FROM task WHERE spawned_by=?", (lease["task_id"],))["n"] == 1


# ---- "Shelly has to figure it out, not me": no redirect, she starts the change herself --------------

REDIRECT_PATTERNS = (
    "propose it with /dev",
    "/dev agent-harbor <",
    "with /dev agent-harbor",
    "go to the mac mini topic",
    "ask in mac mini",
)


def test_chat_prompts_never_send_him_elsewhere_or_to_a_dev_command():
    from agent_harbor.gateway import matters_topic
    from agent_harbor.worker import chat_prompt

    persona = chat_prompt.persona({"conversation_title": "Matters"}, "Mac mini agent Shelly")
    texts = {
        "persona": persona,
        "build_tools_brief": session.BUILD_TOOLS_BRIEF,
        "matters_preamble": matters_topic.matters_preamble(None, [], "UTC"),
    }
    for name, text in texts.items():
        low = text.lower()
        for bad in REDIRECT_PATTERNS:
            assert bad not in low, f"{name} still says {bad!r}"
    low = persona.lower()
    assert "never send him to another chat" in low and "never ask him to type a command" in low
    assert "harbor-handoff" in persona and "dev_request" in persona
    brief = session.BUILD_TOOLS_BRIEF
    assert "dev_request" in brief and "never ask him to" in brief.lower()


async def test_shelly_starts_a_reviewed_change_herself_with_dev_request(w):
    from agent_harbor.engine import ops

    topics = await w.h.start()
    if w.db.project("agent-harbor") is None:
        w.db.register_project("agent-harbor", "agent-harbor")
    w.open()
    await w.desk.deliver()  # makes the Matters topic
    await w.h.gw.handle_update(w.message("read my mail please", w.thread()))
    t = w.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    d = w.h.service.engine_desk
    ctx = d.context_for_task("mini-worker", t)
    assert ctx.origin == "chat" and ctx.actor == "shelly"
    assert ops.op_enabled("dev_request", ("shelly",), ctx.scope)
    assert not ops.op_enabled("dev_request", ("family:andy",), "family:household")
    args = {"objective": "Add a tool that lists unread mail by sender"}
    # an agent's code change needs his one tap (the session may have read untrusted mail)
    r = d.call(ctx, "dev_request", args)
    assert r.status == "needs_approval", r.text
    assert w.db.one("SELECT COUNT(*) AS n FROM task WHERE kind='dev'")["n"] == 0
    from test_engine_tool import approve

    approve(w.h, {"task_id": t["task_id"], "conversation_id": t["conversation_id"]}, r.ask["action"])
    r = d.call(ctx, "dev_request", args)
    assert r.status == "ok", r.text
    dev = w.db.task(r.data["task_id"])
    assert dev["kind"] == "dev" and dev["project"] == "agent-harbor"
    assert dev["conversation_id"] == t["conversation_id"] and "Started by Shelly" in dev["prompt"]
    assert "BEGIN UNTRUSTED DATA" in dev["prompt"]
    # task 0143b: no "5 a day" cap; the identical change again the same day is a loop (refused)
    again = d.call(ctx, "dev_request", args)
    assert again.status == "refused" and "loop detected" in again.text
    # a different change: the approval is used once, so a new one needs his tap again
    assert d.call(ctx, "dev_request", {"objective": "Add a sender summary"}).status == "needs_approval"
    # never from a scheduled job; a project that is not a harbor repo is refused with the list
    job = act.CallContext(
        "shelly", ctx.scope, "owner", "shelly", "job:4", t["task_id"], ctx.conversation_id
    )
    assert d.call(job, "dev_request", args).status == "refused"
    bad = d.call(ctx, "dev_request", {"objective": "Change something somewhere", "project": "nope"})
    assert bad.status == "refused" and "agent-harbor" in bad.text
    assert topics  # topics exist (started)


async def test_handoff_never_hands_over_again_and_runs_in_the_chat_lane(w):
    topics = await w.h.start()
    await w.h.send("check my mail for the dentist", thread_id=topics["macbook"])
    c = w.h.register(MACBOOK_TOKEN)
    lease = c.post("/v1/lease/next").json()["task"]
    cfg = w.h.worker_cfg(agent_name="inky")
    env = handoff.session_env(cfg, lease)
    assert env[handoff.SELF_ENV] == "macbook-worker"
    with open(env[handoff.ENV], "w") as f:
        json.dump({"to": "shelly", "goal": "Search mail for the dentist"}, f)

    def post(path, body, timeout=None):
        return c.post(path, json=body)

    fake = SimpleNamespace(cfg=cfg, agent_id="macbook-worker", _post=post)
    res = SimpleNamespace(ok=True, result="Shelly is on it.")
    WorkerDaemon._handoff(fake, lease, lease["execution_id"], lease["fencing_token"], res, parked=False)
    child = w.db.one("SELECT * FROM task WHERE spawned_by=?", (lease["task_id"],))
    assert child["lane"] in ("chat", "batch") and child["priority"] == 0
    # his stored message is the instruction; the agent's summary is fenced data
    assert "Owner's message (the instruction):\ncheck my mail for the dentist" in child["prompt"]
    assert "BEGIN UNTRUSTED DATA" in child["prompt"]
    # the child itself gets no hand-over file, and the coordinator refuses a hand-over from it
    assert handoff.session_env(cfg, {"kind": "chat", "execution_id": 99, "spawned_by": 1}) == {}
    assert handoff.child_for({"spawned_by": 1}, {"to": "macbook-worker", "goal": "x"}, "mini-worker") is None
    from agent_harbor.coordinator.collab import InvalidChildren

    ex = w.db.one("SELECT * FROM execution WHERE task_id=?", (lease["task_id"],))
    w.db.conn.execute("UPDATE task SET child_key='handoff' WHERE task_id=?", (lease["task_id"],))
    with pytest.raises(InvalidChildren):
        w.h.service.spawn_from_worker(
            "macbook-worker",
            lease["task_id"],
            ex["execution_id"],
            lease["fencing_token"],
            [{"key": "handoff", "prompt": "again", "worker": "mini-worker"}],
            False,
        )


async def test_failed_handoff_tells_him_in_the_reply(w, tmp_path):
    cfg = w.h.worker_cfg(agent_name="inky")
    task = {"kind": "chat", "execution_id": 5, "task_id": 5, "agent_id": "macbook-worker"}
    env = handoff.session_env(cfg, task)
    with open(env[handoff.ENV], "w") as f:
        json.dump({"to": "shelly", "goal": "x"}, f)

    def post(path, body, timeout=None):
        raise OSError("network down")

    fake = SimpleNamespace(cfg=cfg, agent_id="macbook-worker", _post=post)
    res = SimpleNamespace(ok=True, result="Shelly is on it.")
    WorkerDaemon._handoff(fake, task, 5, 1, res, parked=False)
    assert "could not pass this to Shelly" in res.result
    # a lost lease still removes the file
    with open(env[handoff.ENV], "w") as f:
        json.dump({"to": "shelly", "goal": "x"}, f)
    WorkerDaemon._handoff(fake, task, 5, 1, res, parked=False, lost=True)
    assert not __import__("os").path.exists(env[handoff.ENV])


def test_handoff_key_matches_the_coordinator_side():
    from agent_harbor import lanes

    assert handoff.CHILD_KEY == lanes.HANDOFF_KEY
