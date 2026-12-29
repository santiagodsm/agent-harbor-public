"""Task 0135 (WP6): the chat lane's direct API fast path (the design notes, 5.5).

Offline: the SDK is never imported here (a fake client), no network, no Keychain."""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agent_harbor.awareness import models as M
from agent_harbor.worker import fast_path as FP
from agent_harbor.worker import fast_tools as FT
from agent_harbor.worker import router as RT
from agent_harbor.worker import runner_claude

ALLOW = {"budget": {"allowed": True, "reason": "ok"}}
FAKE_KEY = "sk-ant-test-" + "x" * 40  # test-only value, not a real key


def _task(prompt="hola", **kw):
    t = {
        "task_id": 7,
        "execution_id": 70,
        "fencing_token": 1,
        "kind": "chat",
        "prompt": prompt,
        "conversation_id": 3,
        "conversation_title": "General",
        "fast": dict(ALLOW),
    }
    t.update(kw)
    return t


# ---- router ------------------------------------------------------------------------------------------


def test_router_rules():
    on = dict(switch_on=True, key_present=True)
    assert RT.route(_task(), **on) == RT.Route(RT.FAST, "ordinary chat", "chat_fast")
    assert RT.route(_task(), switch_on=False, key_present=True).reason == "switch fast_path off"
    assert RT.route(_task(), switch_on=True, key_present=False).reason == "no API key"
    # the budget guard is the only cap: missing or not allowing -> CLI
    assert RT.route(_task(fast={}), **on).reason == "budget guard unavailable"
    assert RT.route({k: v for k, v in _task().items() if k != "fast"}, **on).path == RT.CLI
    no = _task(fast={"budget": {"allowed": False, "reason": "budget reached 100%"}})
    assert RT.route(no, **on) == RT.Route(RT.CLI, "budget reached 100%")
    assert RT.route(_task(fast={"budget": {"allowed": "yes"}}), **on).path == RT.CLI
    assert RT.route(_task(), api_failures=2, **on).reason == "API failed twice"
    for cmd in ("/dev agent-harbor fix it", "/local hola", "/mini x", "/dev@HarborBot x"):
        assert RT.route(_task(cmd), **on).reason == "work command", cmd
    assert RT.route(_task("/weather"), **on).path == RT.FAST  # not a work command
    assert RT.route(_task(workdir={"path": "/x"}), **on).reason == "project topic"
    assert RT.route(_task(fast={**ALLOW, "project_topic": True}), **on).reason == "project topic"
    doc = _task(fast={**ALLOW, "attachment": {"kind": "document", "mime": "application/pdf"}})
    assert RT.route(doc, **on).reason == "document attached"
    photo = _task(fast={**ALLOW, "attachment": {"kind": "photo", "mime": "image/jpeg"}})
    assert RT.route(photo, **on).path == RT.FAST
    assert RT.route(_task(ask={"ask_id": 1, "resume": True}), **on).reason == "resumes a CLI session"
    assert RT.route(_task(rollover={"from_session_id": "s"}), **on).path == RT.CLI
    assert RT.route(_task(engine={"ticket": "t", "act": True}), **on).reason == "engine step"
    assert RT.route(_task(kind="dev"), **on).path == RT.CLI


@pytest.mark.parametrize(
    "text,hard",
    [
        ("hola", False),
        ("¿qué tengo hoy?", False),
        ("piensa bien: ¿me conviene refinanciar?", True),
        ("Analiza estas dos opciones", True),
        ("think hard about this", True),
        ("full", True),
        ("give me the full list of my reminders", False),
        ("no, eso está mal", True),
        ("That's wrong, the date is Friday", True),
        ("x" * 1501, True),
    ],
)
def test_router_opus_escalation(text, hard):
    r = RT.route(_task(text), switch_on=True, key_present=True)
    assert r.path == RT.FAST and (r.role == "chat_hard") is hard


# ---- models: the two ids, Haiku and Fable refused ------------------------------------------------------


def test_api_model_ids_and_refusals(caplog):
    assert M.api_model_id("sonnet", "chat_fast") == "claude-sonnet-5-5"
    assert M.api_model_id("opus", "chat_hard") == "claude-opus-5-5"
    assert M.api_model_id(None, "chat_hard") == "claude-opus-5-5"
    assert M.api_model_id("claude-opus-5-5", "chat_fast") == "claude-opus-5-5"
    caplog.set_level(logging.WARNING, logger="agent_harbor.awareness.models")
    for bad in ("haiku", "claude-haiku-5-5", "fable", "claude-fable-5-2", "local"):
        assert M.api_model_id(bad, "chat_fast") == "claude-sonnet-5-5", bad
    assert caplog.text.count(M.REFUSED_MARK) == 5
    assert M.ROLES["chat_fast"].default == "sonnet" and M.ROLES["chat_hard"].default == "opus"
    # fallbacks stay in the same family (never Haiku or Fable)
    assert set(M.API_FALLBACK_IDS.values()) == {"claude-sonnet-5", "claude-opus-4-8"}
    for role in ("chat_fast", "chat_hard"):
        req = FP.build_request(_task(), role=role, label="L", tools=FT.tool_list(set()))
        assert "haiku" not in json.dumps(req) and "fable" not in json.dumps(req)
        assert req["fallbacks"] == [{"model": M.API_FALLBACK_IDS[req["model"]]}]
        assert req["output_config"] == {"effort": "low" if role == "chat_fast" else "medium"}
        assert req["thinking"] == {"type": "adaptive"} and req["max_tokens"] == 4000


# ---- cache-stable prefix ------------------------------------------------------------------------------


def test_request_prefix_is_byte_identical_across_turns():
    hist = [
        {"role": "user", "author": "user", "text": "¿qué tengo hoy?"},
        {"role": "assistant", "author": "mini-worker", "text": "Dentista a las 4."},
        {"role": "assistant", "author": "coordinator", "text": "Pilot: recordatorio puesto."},
    ]
    t1 = _task(
        "y mañana?",
        profile="He writes short.",
        awareness="brief A",
        timeline="since: x",
        fast={**ALLOW, "history": hist},
    )
    t2 = dict(t1, awareness="brief B, longer", timeline="since: y", open_failures="one failure")
    tools = FT.tool_list({"cal", "reminders", "mail", "engine", "files", "weather"})
    a = FP.build_request(
        t1,
        role="chat_fast",
        label="mini agent Shelly",
        tools=tools,
        now=datetime(2026, 11, 15, 9, 0, tzinfo=UTC),
    )
    b = FP.build_request(
        t2,
        role="chat_fast",
        label="mini agent Shelly",
        tools=tools,
        now=datetime(2026, 11, 16, 23, 59, tzinfo=UTC),
    )

    def prefix(r):
        return json.dumps([r["tools"], r["system"], r["messages"][:-1]], sort_keys=True, ensure_ascii=False)

    assert prefix(a) == prefix(b)  # everything before the volatile system message
    assert a["messages"][-1]["role"] == "system" and a["messages"][-1] != b["messages"][-1]
    assert "2026-11-15" in a["messages"][-1]["content"] and "brief B" in b["messages"][-1]["content"]
    # nothing volatile in the cached system blocks; breakpoints on persona, profile, last history turn
    sys_text = json.dumps(a["system"])
    assert "2026" not in sys_text and "brief" not in sys_text and "General" not in sys_text
    assert [bool(s.get("cache_control")) for s in a["system"]] == [True, True]
    assert a["messages"][-2]["role"] == "user"  # his message, then the volatile system message
    assert any("cache_control" in c for c in a["messages"][-3]["content"])
    # tools: sorted client tools, then web search; the history alternates and starts with a user turn
    names = [t["name"] for t in a["tools"]]
    assert names[:-1] == sorted(names[:-1]) and a["tools"][-1]["type"] == "web_search_20260209"
    roles = [m["role"] for m in a["messages"][:-1]]
    assert roles == ["user", "assistant", "user"]
    assert "[coordinator] Pilot" in a["messages"][1]["content"][0]["text"]


def test_tools_offered_only_when_enabled():
    names = {t["name"] for t in FT.tool_list({"weather"})}
    assert names == {"weather", "handoff_to_worker", "tool_help", "web_search"}


# ---- key handling ------------------------------------------------------------------------------------


def test_key_never_in_child_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", FAKE_KEY)
    env = runner_claude._child_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert FAKE_KEY not in json.dumps(env)


def test_key_read_keychain_then_secrets_file_never_into_environ(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    k = FP.read_api_key(
        tmp_path / "none.env", keychain=lambda s: FAKE_KEY if s == FP.KEYCHAIN_SERVICE else ""
    )
    assert k.reveal() == FAKE_KEY and FAKE_KEY not in repr(k) and FAKE_KEY not in str(k)
    assert "ANTHROPIC_API_KEY" not in os.environ
    f = tmp_path / "secrets.env"
    f.write_text(f"ANTHROPIC_API_KEY={FAKE_KEY}\nOTHER=1\n")
    os.chmod(f, stat.S_IRUSR | stat.S_IWUSR)

    def locked(s):
        raise RuntimeError("locked")

    assert FP.read_api_key(f, keychain=locked).reveal() == FAKE_KEY
    os.chmod(f, 0o644)  # group/other readable: refused
    assert FP.read_api_key(f, keychain=locked) is None
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_tool_subprocess_env_has_no_key(monkeypatch, tmp_path):
    """The adapters' env comes from session.prepare over _child_env: no key even if the lane's own
    environment had one; and a CLI tool really runs with that env."""
    from agent_harbor.worker.settings import WorkerConfig

    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    cat = tmp_path / "catalog"
    (cat / "tools").mkdir(parents=True)
    (cat / "skills").mkdir()
    cfg = WorkerConfig(
        catalog_dir=cat,
        audit_log_path=tmp_path / "audit.jsonl",
        session_root=tmp_path / "s",
        personal_tools_root=tmp_path / "pt",
    )
    ctx = FT.prepare(cfg, _task())
    try:
        assert "ANTHROPIC_API_KEY" not in ctx.env and FAKE_KEY not in json.dumps(ctx.env)
        assert "HARBOR_ASK_FILE" not in ctx.env
        code, out, _ = FT._run(["/usr/bin/env"], ctx.env)
        assert code == 0 and FAKE_KEY not in out and "ANTHROPIC_API_KEY" not in out
    finally:
        ctx.cleanup()


# ---- tool adapters --------------------------------------------------------------------------------------


def test_cli_argv_validation():
    e, argv = FT.cli_argv("calendar", {"action": "events", "from": "2026-11-15", "to": "2026-11-16"})
    assert (e, argv) == ("cal", ["harbor-cal", "events", "--from", "2026-11-15", "--to", "2026-11-16"])
    e, argv = FT.cli_argv(
        "calendar",
        {"action": "create", "title": "Dentista", "start": "2026-11-17T16:00", "end": "2026-11-17T17:00"},
        7,
    )
    assert argv[argv.index("--url") + 1].startswith("harbor://action/fast-7-calendar-")
    again = FT.cli_argv(
        "calendar",
        {"action": "create", "title": "Dentista", "start": "2026-11-17T16:00", "end": "2026-11-17T17:00"},
        7,
    )[1]
    assert again == argv  # same input, same key: a retry cannot create a second event
    with pytest.raises(FT.BadInput):
        FT.cli_argv("calendar", {"action": "events", "from": "--delete-all", "to": "2026-11-16"})
    with pytest.raises(FT.BadInput):
        FT.cli_argv("calendar", {"action": "move", "url": "x-apple://123", "start": "2026-11-17"})
    with pytest.raises(FT.BadInput):
        FT.cli_argv("mail_search", {"action": "recent", "days": 30})
    assert FT.cli_argv("mail_search", {"action": "read", "message_id": "<a@b>"})[1][-1] == "<a@b>"
    with pytest.raises(FT.BadInput):
        FT.cli_argv("calendar", {"action": "delete"})
    # matters: explicit id only, never words
    assert FT.mcp_call("matters", {"action": "done", "id": 6}) == (
        "engine",
        "matter_close",
        {"id": 6, "outcome": "done"},
    )
    with pytest.raises(FT.BadInput):
        FT.mcp_call("matters", {"action": "drop", "ref": "the bill"})
    assert FT.mcp_call("memory", {"action": "search", "query": "dentista"})[1] == "memory_search"


def test_tool_run_writes_audit_line_and_refuses_disabled(tmp_path):
    ctx = FT.ToolContext(
        env={"PATH": "/usr/bin:/bin"},
        available=set(),
        audit_path=str(tmp_path / "a.jsonl"),
        agent="shelly",
        task_id=7,
    )
    text, err = FT.run(ctx, "weather", {"action": "now"})
    assert err and "not available" in text
    rec = json.loads((tmp_path / "a.jsonl").read_text().splitlines()[0])
    assert rec["tool"] == "fast:weather" and rec["task"] == 7 and rec["agent"] == "shelly"


def test_tool_run_cli_with_fake_binary(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = bindir / "harbor-weather"
    tool.write_text('#!/bin/sh\necho "{\\"args\\": \\"$*\\"}"\n')
    tool.chmod(0o755)
    ctx = FT.ToolContext(env={"PATH": f"{bindir}:/usr/bin:/bin"}, available={"weather"})
    text, err = FT.run(ctx, "weather", {"action": "forecast", "days": 3, "place": "Austin"})
    assert not err and "forecast --place Austin --days 3" in text and FT.FENCE_BEGIN in text


# ---- the turn: fake SDK client ------------------------------------------------------------------------


def _usage(i=10, o=5, cr=0, cw=0):
    return {
        "input_tokens": i,
        "output_tokens": o,
        "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": cw,
    }


def _msg(content, stop="end_turn", model="claude-sonnet-5-5", usage=None):
    return SimpleNamespace(content=content, stop_reason=stop, model=model, usage=usage or _usage())


class _Stream:
    def __init__(self, msg):
        self.msg = msg

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for b in self.msg.content:
            if b.get("type") == "text":
                yield SimpleNamespace(
                    type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=b["text"])
                )

    def get_final_message(self):
        return self.msg


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **req):
        self.requests.append(json.loads(json.dumps(req)))
        nxt = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(nxt, Exception):
            raise nxt
        return _Stream(nxt)


class ApiErr(Exception):
    def __init__(self, code):
        super().__init__(f"status {code}")
        self.status_code = code


def _fp(script, record=True, tools_run=None):
    rows: list[dict] = []

    def rec(task, new):
        rows.extend(new)
        return record

    client = FakeClient(script)
    fp = FP.FastPath(
        client,
        record=rec,
        tool_ctx_factory=lambda cfg, t: FT.ToolContext(
            env={}, available={"cal", "reminders", "mail", "engine", "files", "weather"}
        ),
    )
    return fp, client, rows


def test_turn_answers_and_records_each_call():
    fp, client, rows = _fp([_msg([{"type": "text", "text": "¡Hola! ¿En qué te ayudo?"}])])
    seen = []
    sink = SimpleNamespace(text=seen.append, status=lambda s: None, tool=lambda *a: None, stopped=False)
    res = fp.run(None, _task(), "L", "chat_fast", sink=sink)
    assert res.handled and res.text.startswith("¡Hola") and seen == ["¡Hola! ¿En qué te ayudo?"]
    assert len(rows) == 1 and rows[0]["model"] == "claude-sonnet-5-5" and rows[0]["status"] == "ok"
    assert rows[0]["input_tokens"] == 10 and rows[0]["message_preview"] == "hola"
    assert client.requests[0]["model"] == "claude-sonnet-5-5"


def test_tool_loop_then_answer(monkeypatch):
    calls = []
    monkeypatch.setattr(FT, "run", lambda ctx, name, inp: calls.append((name, inp)) or ("ok", False))
    use = {"type": "tool_use", "id": "tu1", "name": "weather", "input": {"action": "now"}}
    fp, client, rows = _fp([_msg([use], stop="tool_use"), _msg([{"type": "text", "text": "Soleado."}])])
    res = fp.run(None, _task("¿clima?"), "L", "chat_fast")
    assert res.handled and res.text == "Soleado." and calls == [("weather", {"action": "now"})]
    second = client.requests[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-1]["content"][0]["tool_use_id"] == "tu1"
    assert second[-3]["role"] == "system"  # the volatile message stays before the tool rounds
    assert len(rows) == 2 and res.tools_used == ["weather"]


def test_handoff_continues_on_cli_with_goal():
    use = {
        "type": "tool_use",
        "id": "h",
        "name": "handoff_to_worker",
        "input": {"goal": "reply to Ana's email", "why": "sending"},
    }
    fp, _, _ = _fp([_msg([use], stop="tool_use")])
    res = fp.run(None, _task("contéstale a Ana"), "L", "chat_fast")
    assert not res.handled and res.reason == "handoff" and res.handoff["goal"] == "reply to Ana's email"
    p = FP.handoff_prompt(_task("contéstale a Ana"), res)
    assert p.startswith("contéstale a Ana") and "reply to Ana's email" in p


def test_two_api_errors_fall_back_and_non_retryable_at_once():
    fp, client, rows = _fp([ApiErr(529), ApiErr(500), _msg([{"type": "text", "text": "x"}])])
    res = fp.run(None, _task(), "L", "chat_fast")
    assert not res.handled and res.reason == "API failed twice" and res.api_errors == 2
    assert [r["status"] for r in rows] == ["error", "error"] and len(client.requests) == 2
    fp, client, _ = _fp([ApiErr(529), _msg([{"type": "text", "text": "ok"}])])
    assert fp.run(None, _task(), "L", "chat_fast").handled  # one error: retried once
    fp, client, _ = _fp([ApiErr(400)])
    res = fp.run(None, _task(), "L", "chat_fast")
    assert not res.handled and res.reason == "API error 400" and len(client.requests) == 1


def test_ledger_down_stops_the_fast_path():
    fp, _, _ = _fp([_msg([{"type": "text", "text": "hola"}])], record=False)
    res = fp.run(None, _task(), "L", "chat_fast")
    assert not res.handled and res.reason == "ledger unavailable"


def test_no_turn_cost_cap():
    """Task 0143b: no per-turn dollar cap (was $0.40); only the $100/month guard limits API spend.
    An expensive turn is not cut for its cost (here it ends at the routing round-trip limit)."""
    big = _usage(i=150_000, o=1000)  # 150k uncached Sonnet tokens = $0.31 + output per round trip
    use = {"type": "tool_use", "id": "t", "name": "weather", "input": {"action": "now"}}
    fp, _, rows = _fp([_msg([use], stop="tool_use", usage=big)])
    res = fp.run(None, _task(), "L", "chat_fast")
    assert not hasattr(FP, "TURN_CAP_USD")
    assert res.reason == "round-trip cap" and res.cost_usd > 1.0


def test_round_trip_cap_escalates_to_opus_once_then_hands_off(monkeypatch):
    monkeypatch.setattr(FT, "run", lambda ctx, name, inp: ("ok", False))
    use = {"type": "tool_use", "id": "t", "name": "weather", "input": {"action": "now"}}
    fp, client, _ = _fp([_msg([use], stop="tool_use", usage=_usage(1, 1))])
    res = fp.run(None, _task(), "L", "chat_fast")
    models = [r["model"] for r in client.requests]
    assert models[:6] == ["claude-sonnet-5-5"] * 6 and models[6:] == ["claude-opus-5-5"] * 6
    assert not res.handled and res.reason == "round-trip cap"


def test_refusal_goes_to_cli():
    fp, _, rows = _fp([_msg([], stop="refusal")])
    res = fp.run(None, _task(), "L", "chat_fast")
    assert not res.handled and rows[0]["status"] == "refusal"


# ---- daemon: router + fallback in the same lease ------------------------------------------------------


def _daemon(fast, monkeypatch, switch=True):
    from agent_harbor.awareness import switches
    from agent_harbor.worker.daemon import WorkerDaemon
    from agent_harbor.worker.settings import WorkerConfig

    monkeypatch.setattr(switches, "enabled", lambda k: switch if k == "fast_path" else True)
    cli = []

    def run_task(cfg, task, label, tick):
        cli.append(task["prompt"])
        return runner_claude.RunResult(True, "cli answer", None, "sess", 0.1, 1, 10, "2.1.311")

    d = WorkerDaemon(
        WorkerConfig(lane="chat"), client=None, run_task=run_task, fast=fast, journal=SimpleNamespace()
    )
    return d, cli


def test_daemon_fast_answer_and_fallbacks(monkeypatch):
    fp, _, _ = _fp([_msg([{"type": "text", "text": "rápido"}])])
    d, cli = _daemon(fp, monkeypatch)
    r = d.run_chat(_task(), "L", lambda: True)
    assert r.ok and r.result == "rápido" and r.session_id is None and r.cost_usd is None and cli == []
    # budget at 100%: never calls the API
    fp2, client2, _ = _fp([_msg([{"type": "text", "text": "x"}])])
    d, cli = _daemon(fp2, monkeypatch)
    r = d.run_chat(_task(fast={"budget": {"allowed": False, "reason": "100%"}}), "L", lambda: True)
    assert r.result == "cli answer" and client2.requests == [] and cli == ["hola"]
    # two API errors: the same lease continues on the CLI path with a note
    fp3, _, _ = _fp([ApiErr(503)])
    d, cli = _daemon(fp3, monkeypatch)
    r = d.run_chat(_task(), "L", lambda: True)
    assert r.result == "cli answer" and "API failed twice" in cli[0]
    # switch off
    fp4, client4, _ = _fp([_msg([{"type": "text", "text": "x"}])])
    d, cli = _daemon(fp4, monkeypatch, switch=False)
    assert d.run_chat(_task(), "L", lambda: True).result == "cli answer" and client4.requests == []


# ---- coordinator: lease fields and ledger endpoint ------------------------------------------------------


def test_fast_lease_history_and_guard(tmp_path, monkeypatch):
    from phase1_helpers import AUTH, Harness

    from agent_harbor.coordinator import fast_api

    h = Harness(tmp_path)
    cid = h.db.conversation_for(AUTH, 0, "general", "General", None)["conversation_id"]
    now = h.db.now()
    with h.db.tx() as c:
        for d, a, t, tid in (
            ("in", "user", "uno", None),
            ("out", "mini-worker", "respuesta", None),
            ("in", "user", "hola", 99),
        ):
            c.execute(
                "INSERT INTO message (conversation_id, direction, author, task_id, text, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (cid, d, a, tid, t, now),
            )
        c.execute("UPDATE message SET attachment_json=? WHERE text='hola'", ('{"kind": "document"}',))
        hist, att = fast_api.history(c, 99, cid, "hola")
    assert [m["text"] for m in hist] == ["uno", "respuesta"] and att == {"kind": "document"}
    monkeypatch.setattr(fast_api, "_switch_on", lambda: True)
    lease = {"kind": "chat", "task_id": 99, "conversation_id": cid, "prompt": "hola"}
    out = fast_api.lease_fields(h.service, "mini-chat", lease)
    # task 0138: WP7 is wired; an empty ledger is within the default $100 budget
    assert out["fast"]["budget"]["allowed"] is True and out["fast"]["budget"]["level"] == "ok"
    from agent_harbor.usage import budget as B

    def _boom(db):
        raise RuntimeError("db down")

    monkeypatch.setattr(B, "status", _boom)
    out = fast_api.lease_fields(h.service, "mini-chat", lease)
    assert "budget" not in out["fast"]  # guard unreadable -> no verdict -> no fast path
    assert RT.route(out, switch_on=True, key_present=True).path == RT.CLI
    # batch worker: no fast block (task 0141: every chat lease carries his /model choice)
    assert fast_api.lease_fields(h.service, "mini-worker", lease) == lease | {"chat_model": "auto"}
    monkeypatch.setattr(fast_api, "_budget_state", lambda db: {"allowed": True, "reason": "ok"})
    out = fast_api.lease_fields(h.service, "mini-chat", lease)
    assert out["fast"]["budget"]["allowed"] is True


def test_ledger_endpoint_checks_owner_and_fails_closed_without_wp7(tmp_path, monkeypatch):
    from phase1_helpers import AUTH, MINI_TOKEN, Harness

    from agent_harbor.coordinator import fast_api

    h = Harness(tmp_path)
    c = h.register(MINI_TOKEN)
    cid = h.db.conversation_for(AUTH, 0, "general", "General", None)["conversation_id"]
    h.db.create_task(cid, "hola", None)
    lease = c.post("/v1/lease/next").json()["task"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    row = {"ts": "2026-11-15T22:00:00Z", "model": "claude-sonnet-5-5", "input_tokens": 10, "output_tokens": 4}
    url = f"/v1/executions/{eid}/llm_calls"
    assert c.post(url, json={"fencing_token": fence + 1, "calls": [row]}).status_code == 409
    assert h.client(None).post(url, json={"fencing_token": fence, "calls": [row]}).status_code == 401
    try:
        import agent_harbor.usage.ledger  # noqa: F401 - WP7 merged: the real ledger answers 200
    except ImportError:
        assert c.post(url, json={"fencing_token": fence, "calls": [row]}).status_code == 503  # no ledger
    got = []
    monkeypatch.setattr(fast_api, "_record", lambda db, r: got.append(r))
    r = c.post(url, json={"fencing_token": fence, "calls": [row, dict(row, status="error")]})
    assert r.status_code == 200 and r.json()["recorded"] == 2
    assert got[0]["path"] == "fast" and got[0]["cost_kind"] == "real" and got[0]["execution_id"] == eid
    assert got[0]["conversation_id"] == cid and got[0]["agent"] == "mini-worker"


def test_ledger_endpoint_with_wp7_ledger_records_real_row(tmp_path):
    """Lights up once WP7's ledger is merged (integration 0138): a real row with cost from WP7."""
    pytest.importorskip("agent_harbor.usage.ledger")
    from phase1_helpers import AUTH, MINI_TOKEN, Harness

    h = Harness(tmp_path)
    c = h.register(MINI_TOKEN)
    cid = h.db.conversation_for(AUTH, 0, "general", "General", None)["conversation_id"]
    h.db.create_task(cid, "hola", None)
    lease = c.post("/v1/lease/next").json()["task"]
    row = {
        "ts": "2026-11-15T23:06:40.112143Z",
        "model": "claude-sonnet-5-5",
        "input_tokens": 194,
        "output_tokens": 25,
        "cache_read_tokens": 0,
        "cache_write_5m_tokens": 6682,
        "cache_write_1h_tokens": 0,
        "web_searches": 0,
        "latency_ms": 1861,
        "ttft_ms": 1213,
        "status": "ok",
        "stop_reason": "end_turn",
        "message_preview": "hola",
    }
    r = c.post(
        f"/v1/executions/{lease['execution_id']}/llm_calls",
        json={"fencing_token": lease["fencing_token"], "calls": [row]},
    )
    assert r.status_code == 200, r.text
    got = h.db.one("SELECT path, cost_kind, model, cache_write_5m_tokens, cost_usd FROM llm_call")
    assert tuple(got)[:4] == ("fast", "real", "claude-sonnet-5-5", 6682) and got["cost_usd"] > 0.016


def test_stream_full_text_tool_lines_and_stop(monkeypatch):
    monkeypatch.setattr(FT, "run", lambda ctx, name, inp: ("ok", False))
    use = {"type": "tool_use", "id": "t", "name": "calendar", "input": {"action": "calendars"}}
    two = _msg([{"type": "text", "text": "Hola "}, {"type": "text", "text": "Owner"}])
    fp, _, _ = _fp([_msg([use], stop="tool_use"), two])
    texts, tools = [], []
    sink = SimpleNamespace(
        text=texts.append, status=lambda s: None, tool=lambda n, d=None: tools.append(n), stopped=False
    )
    assert fp.run(None, _task(), "L", "chat_fast", sink=sink).handled
    assert texts == ["Hola ", "Hola Owner"] and tools == ["calendar"]  # full text, WP5 tool keys
    # Stop pressed (WP5 `stopped`): the turn ends without the CLI path and without a reply
    fp, client, rows = _fp([_msg([{"type": "text", "text": "x"}])])
    stopped = SimpleNamespace(text=lambda t: None, status=lambda s: None, tool=lambda *a: None, stopped=True)
    res = fp.run(None, _task(), "L", "chat_fast", sink=stopped)
    assert not res.handled and res.reason == "lease lost" and client.requests == []


# ---- integration 0138: a stream cut by Stop or an error still records what it spent ------------------


class _PartialStream(_Stream):
    """message_start (input usage), text, an optional message_delta, then Stop or an error."""

    def __init__(self, delta_out=None, fail=None, sink=None):
        super().__init__(None)
        self.delta_out, self.fail, self.sink = delta_out, fail, sink

    def __iter__(self):
        yield SimpleNamespace(
            type="message_start", message=SimpleNamespace(usage=_usage(i=1200, o=1, cw=800))
        )
        yield SimpleNamespace(
            type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="Hola, " * 20)
        )
        if self.delta_out is not None:
            yield SimpleNamespace(type="message_delta", usage={"output_tokens": self.delta_out})
        if self.fail is not None:
            raise self.fail
        if self.sink is not None:
            self.sink.stopped = True
        yield SimpleNamespace(type="ping")


def test_stopped_stream_records_partial_usage():
    sink = SimpleNamespace(text=lambda t: None, status=lambda s: None, tool=lambda *a: None, stopped=False)
    fp, client, rows = _fp([_msg([])])
    client.beta.messages.stream = lambda **req: _PartialStream(delta_out=37, sink=sink)
    res = fp.run(None, _task(), "L", "chat_fast", sink=sink)
    assert not res.handled and res.reason == "lease lost"
    (row,) = rows
    assert row["status"] == "capped" and row["stop_reason"] == "stopped:partial"
    assert row["input_tokens"] == 1200 and row["cache_write_5m_tokens"] == 800 and row["output_tokens"] == 37


def test_stream_error_after_tokens_records_an_estimate():
    fp, client, rows = _fp([_msg([])])
    client.beta.messages.stream = lambda **req: _PartialStream(fail=ApiErr(400))
    res = fp.run(None, _task(), "L", "chat_fast")
    assert not res.handled and res.reason == "API error 400"
    (row,) = rows
    assert row["status"] == "error" and row["stop_reason"] == "400:estimated"
    assert row["input_tokens"] == 1200 and row["output_tokens"] == (len("Hola, " * 20) + 3) // 4
    assert res.cost_usd > 0
    # an error before any token (connection refused): no usage, plain reason as before
    fp, _, rows = _fp([ApiErr(400)])
    fp.run(None, _task(), "L", "chat_fast")
    assert rows[0]["stop_reason"] == "400" and "input_tokens" not in rows[0]


def test_tool_timeout_never_hangs_on_a_grandchild_holding_the_pipes(tmp_path, monkeypatch):
    """Integration 0138: after the kill, communicate() has its own timeout. A grandchild in its
    own session survives killpg and keeps stdout open; the call still returns."""
    import os
    import signal
    import sys
    import time

    monkeypatch.setattr(FT, "TIMEOUT_S", 0.5)
    monkeypatch.setattr(FT, "REAP_TIMEOUT_S", 0.5)
    pidf = tmp_path / "pid"
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen(['sleep', '30'], start_new_session=True)\n"
        f"open({str(pidf)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(30)\n"
    )
    t = time.monotonic()
    try:
        rc, _out, err = FT._run([sys.executable, "-c", code], dict(os.environ))
        assert rc == -1 and "timed out" in err and time.monotonic() - t < 5
    finally:
        if pidf.exists():
            try:
                os.kill(int(pidf.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
