"""Task 0100 (F1): failure records, the plain-code classifier, turn limits per kind, the new chat
lines, /failures and /failure <n>, the engine ops and the CLI (handoff 2026-10-29 item 1 points
1-4 and 6; section 18 "0100 F1")."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness, cb_update

from agent_harbor import failures as F
from agent_harbor.awareness import switches as SW
from agent_harbor.engine.act import ACT_CLASS, HANDOFF_CLASS, CallContext
from agent_harbor.engine.store import EngineStore
from agent_harbor.worker import runner_claude as RC
from agent_harbor.worker.daemon import WorkerDaemon
from agent_harbor.worker.settings import WorkerConfig

REQUEST_411 = "mark the Concertly email as spam and unsubscribe"
SECRET = "SECRET-MAIL-BODY-7731"  # stands for personal content in error text / last message


@pytest.fixture(autouse=True)
def _switches(tmp_path):
    """Switch file with everything on (the default); tests flip `replan` when they need to."""
    sw = tmp_path / "awareness.json"
    sw.write_text("{}")
    sw.chmod(0o600)
    SW.set_path(sw)
    yield sw
    SW.set_path(None)
    F.clear_runtime_handlers()


def _replan(sw: Path, on: bool) -> None:
    # task 0131: chat_prompt_v2 off pins F1's own final line (v2's plain turn-limit line is tested in
    # tests/test_chat_prompt_0131.py)
    sw.write_text(json.dumps({"replan": on, "chat_prompt_v2": False}))
    sw.chmod(0o600)
    SW.set_path(sw)


def _person(h: Harness, person="owner", uid=AUTH) -> None:
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO profile_person (person, telegram_user_id, created_at) VALUES (?, ?, ?)",
            (person, uid, h.db.now()),
        )


def _setting(h: Harness, key: str, value, person="owner", scope="personal:owner") -> None:
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
            " VALUES (?, ?, ?, ?, 1, 0, ?)",
            (person, scope, key, json.dumps(value), h.db.now()),
        )


def _conv(h: Harness, chat_id=AUTH) -> int:
    return int(h.db.conversation_for(chat_id, None, None, "General", "mini-worker")["conversation_id"])


def _complete(mini, lease, **body):
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "failed", **body},
    )
    assert r.status_code == 200, r.text
    return r


def _audit_tool(h: Harness, task_id: int, command: str) -> None:
    h.db.audit(
        "shelly", "tool.Bash", "ok", entity=f"task:{task_id}", metadata={"tool": "Bash", "command": command}
    )


def _texts(h: Harness) -> list[str]:
    return [r["text"] for r in h.db.query("SELECT text FROM outbound_message ORDER BY id")]


def _rows(h: Harness):
    return h.db.query("SELECT * FROM run_failure ORDER BY failure_id")


def _task_411(h: Harness, mini):
    """The task 411 fixture: 8-turn limit, error_max_turns after 9 turns, audit rows for
    harbor-mail recent/read only (with arguments that must never reach the record)."""
    cid = _conv(h)
    tid = h.db.create_task(cid, REQUEST_411, "mini-worker")
    lease = mini.post("/v1/lease/next").json()["task"]
    _audit_tool(h, tid, "harbor-mail recent --account icloud --days 3")
    _audit_tool(h, tid, "harbor-mail read --account icloud --id 48213")
    _audit_tool(h, tid, "HARBOR_TOKEN=abc123 harbor-mail recent --query Concertly")
    _complete(
        mini,
        lease,
        error=f"claude reported an error (error_max_turns): {SECRET}",
        num_turns=9,
        cost_usd=0.35,
        duration_ms=95_000,
        model="opus",
        failure={
            "subtype": "error_max_turns",
            "num_turns": 9,
            "turn_limit": 8,
            "exit_code": 1,
            "last_message": f"I found the email. {SECRET}",
        },
    )
    return tid, lease


# ---- the classifier --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rec, cls",
    [
        ({"error_subtype": "error_max_turns"}, "turn_limit"),
        ({"error_text": "claude reported an error (error_max_turns)"}, "turn_limit"),
        ({"error_text": "Claude AI usage limit reached|1761780000"}, "transient"),
        (
            {"error_text": "claude reported an error (success): You've hit your limit · resets 5pm"},
            "transient",
        ),
        ({"error_text": "claude exited 1 without JSON output: overloaded"}, "transient"),
        ({"error_text": "timed out after 900s"}, "transient"),
        ({"error_text": "lease lost; claude stopped"}, "transient"),
        ({"error_text": "connector answered HTTP 503"}, "transient"),
        ({"exit_code": 3, "error_text": "harbor-mail: failed"}, "needs_setup"),
        ({"error_text": "harbor-mac exit 3: not set up (run the setup session)"}, "needs_setup"),
        ({"error_text": "helper_too_old: harbor-mac 1.4.0 < 1.5.0"}, "needs_setup"),
        ({"error_text": "Automation: not_authorized for Mail"}, "needs_setup"),
        ({"error_text": "not run: switch browser is off"}, "needs_setup"),
        ({"error_text": "claude --version reports 2.1.999; pinned 2.1.311. Refusing to run."}, "needs_setup"),
        ({"error_text": "approval rejected by Owner"}, "permission"),
        ({"error_text": "refused (access drive.work is read)"}, "permission"),
        ({"error_text": "ambiguous: more than one contact matches 'Ana'"}, "bad_input"),
        ({"error_text": "unknown recipient pepe"}, "bad_input"),
        ({"error_subtype": "error_max_budget_usd"}, "budget"),
        ({"error_text": "engine budget exhausted for today"}, "budget"),
        ({"error_text": "Traceback (most recent call last):\n  KeyError: 'x'"}, "bug"),
        ({"error_text": "ValueError: this run job has no page to read"}, "bug"),
        ({"error_text": "boom"}, "unknown"),
        ({}, "unknown"),
    ],
)
def test_classifier_plain_code(rec, cls):
    assert F.classify(rec) == F.CauseClass(cls)


def test_tool_names_never_keep_arguments():
    assert F.command_tools("HARBOR_TOKEN=abc harbor-mail read --id 123 && curl -u a:b https://x | head") == [
        "harbor-mail read",
        "curl",
        "head",
    ]
    assert F.command_tools("cd /tmp; git push origin main") == ["cd", "git push"]
    assert F.command_tools("echo owner@example.com") == ["echo"]
    assert F.command_tools("harbor-mail 48213") == ["harbor-mail"]  # a number is never a subcommand
    assert F.tool_names("mcp__engine__call", {"op": "memory_list", "args": {"x": SECRET}}) == [
        "engine.call memory_list"
    ]
    assert F.tool_names("Read", {"file_path": "/Users/x/secret.txt"}) == ["Read"]


# ---- every failure path writes exactly one record ----------------------------------------------------


def test_task_411_fixture_record_turn_limit_and_tools_tried(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    tid, lease = _task_411(h, mini)
    (rec,) = _rows(h)
    assert (rec["origin"], rec["task_id"], rec["execution_id"]) == ("chat", tid, lease["execution_id"])
    assert (rec["person"], rec["scope"], rec["caller"], rec["owner"]) == (
        "owner",
        "personal:owner",
        "shelly",
        "owner",
    )
    assert rec["cause_class"] == "turn_limit" and rec["error_subtype"] == "error_max_turns"
    assert (rec["turns_used"], rec["turn_limit"], rec["model"]) == (9, 8, "opus")
    assert rec["cost_usd"] == pytest.approx(0.35) and rec["duration_s"] == pytest.approx(95.0)
    assert rec["request"] == REQUEST_411 and rec["attempt"] == 1
    # 0117: F2 is merged and `replan` is on here, so F2 picked up F1's record in the same fire()
    assert rec["status"] == "diagnosing" and rec["diagnosis_task_id"] is not None
    assert rec["original_task_id"] == tid and rec["agent_id"] == "mini-worker"
    assert json.loads(rec["tools_tried"]) == [
        {"count": 2, "name": "harbor-mail recent"},
        {"count": 1, "name": "harbor-mail read"},
    ]
    for leak in ("icloud", "48213", "abc123", "Concertly", "--"):
        assert leak not in rec["tools_tried"], leak
    assert len(rec["error_signature"]) == 64 and SECRET in rec["last_message"]
    # the new chat line, no "failed: claude reported an error (...)"
    texts = _texts(h)
    assert any(
        t.endswith("I ran out of steps on this (8 of 8). Checking why and trying another way.") for t in texts
    )
    assert not any("failed: " in t for t in texts if not t.startswith("🐬"))
    assert not any(SECRET in t for t in texts if "Shelly" in t)


def test_final_line_with_show_details_when_replan_is_off(tmp_path, _switches):
    _replan(_switches, False)
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    _task_411(h, mini)
    (rec,) = _rows(h)
    row = h.db.one("SELECT * FROM outbound_message WHERE text LIKE '%could not finish%'")
    assert row is not None
    assert "Tried: harbor-mail recent (2), harbor-mail read (1)." in row["text"]
    assert "Cause: ran out of steps (8 of 8)." in row["text"] and SECRET not in row["text"]
    kb = json.loads(row["reply_markup"])["inline_keyboard"]
    assert kb[0][0]["text"] == "Show details" and kb[0][0]["callback_data"] == F.callback("s", rec)
    assert F.get(h.db, rec["failure_id"])["told_at"] is not None


@pytest.mark.parametrize("cls, origin", [(None, "chat"), (ACT_CLASS, "act"), (HANDOFF_CLASS, "run")])
def test_chat_act_and_run_failures_write_exactly_one_record(tmp_path, cls, origin):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    tid = h.db.create_task(_conv(h), "do the thing", "mini-worker", capability_class=cls)
    lease = mini.post("/v1/lease/next").json()["task"]
    _complete(mini, lease, error="claude exited 1 without JSON output: overloaded")
    # a replayed completion (same execution) is a duplicate and never writes a second row
    r = mini.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "failed", "error": "again"},
    )
    assert r.status_code == 409
    (rec,) = _rows(h)
    assert (rec["origin"], rec["task_id"], rec["cause_class"]) == (origin, tid, "transient")
    # /retry and a second failure: a second record linked to the first (attempt 2)
    ok, _ = h.db.retry_task(tid, actor=f"telegram:{AUTH}")
    assert ok
    lease2 = mini.post("/v1/lease/next").json()["task"]
    _complete(mini, lease2, error="claude exited 1 without JSON output: overloaded")
    a, b = _rows(h)
    assert (b["attempt"], b["parent_failure_id"], b["original_task_id"]) == (2, a["failure_id"], tid)
    assert a["error_signature"] == b["error_signature"]  # the same-error rule's key (F2 uses it)


def _job(h: Harness, kind="run", creator="shelly", task_id=None) -> tuple[int, int]:
    now = h.db.now()
    with h.db.tx() as c:
        jid = c.execute(
            "INSERT INTO job (caller, scope, owner, creator, kind, title, schedule, tz, anchor_at,"
            " created_at, updated_at) VALUES ('shelly', 'personal:owner', 'owner', ?, ?,"
            " 'Morning brief', 'every 1d', 'UTC', ?, ?, ?)",
            (creator, kind, now, now, now),
        ).lastrowid
        rid = c.execute(
            "INSERT INTO job_run (job_id, caller, scope, owner, slot, state, task_id, fired_at) VALUES"
            " (?, 'shelly', 'personal:owner', 'owner', ?, 'dispatched', ?, ?)",
            (jid, now, task_id, now),
        ).lastrowid
    return int(jid), int(rid)


def test_job_run_failure_writes_one_record_and_never_a_second(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    seen = []
    F.on_failure(lambda ctx, ev: seen.append(ev))
    jid, rid = _job(h)
    store = EngineStore(h.db)
    store.finish_run(rid, False, "ValueError: this run job has no page to read")
    store.finish_run(rid, False, "again")  # already final
    (rec,) = _rows(h)
    assert (rec["origin"], rec["job_id"], rec["run_id"], rec["task_id"]) == ("job", jid, rid, None)
    assert rec["request"] == f"job {jid}: Morning brief" and rec["cause_class"] == "bug"
    assert rec["person"] == "owner" and rec["scope"] == "personal:owner"
    assert len(seen) == 1 and seen[0].failure_id == rec["failure_id"]  # F3 gets the record's id
    # the next run's failure is the job's attempt 2
    _, rid2 = _job(h)
    store.finish_run(rid2, False, "boom")
    assert len(_rows(h)) == 2


@pytest.mark.parametrize("job_first", [True, False])
def test_job_step_task_and_job_run_share_one_record(tmp_path, job_first):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    tid = h.db.create_task(_conv(h), "fenced mail text " + SECRET, "mini-worker", capability_class="engine_x")
    jid, rid = _job(h, task_id=tid)
    lease = mini.post("/v1/lease/next").json()["task"]
    store = EngineStore(h.db)
    if job_first:
        store.finish_run(rid, False, "step failed")
    _complete(mini, lease, error="timed out after 900s", num_turns=3)
    if not job_first:
        store.finish_run(rid, False, "step failed")
    (rec,) = _rows(h)
    assert (rec["task_id"], rec["execution_id"], rec["job_id"], rec["run_id"]) == (
        tid,
        lease["execution_id"],
        jid,
        rid,
    )
    assert SECRET not in (rec["request"] or "")  # an engine step's prompt (T3) is never the request


def test_local_failures_write_one_record_each_and_the_final_line(tmp_path, _switches):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    cid = _conv(h)
    tid = h.db.create_task(
        cid, "classify this", "mini-worker", kind="local", capability_class="classify", route="cloud"
    )
    lease = mini.post("/v1/lease/next").json()["task"]
    assert lease["task_id"] == tid
    _complete(mini, lease, error="output failed validation")
    (rec,) = _rows(h)
    assert (rec["origin"], rec["task_id"], rec["task_kind"]) == ("local", tid, "local")
    row = h.db.one("SELECT * FROM outbound_message WHERE text LIKE '%could not finish%'")
    assert row is not None and "Show details" in row["reply_markup"]
    assert "output failed validation" in row["text"]  # unknown cause: the short error is said


# ---- turn limits from settings reach --max-turns ------------------------------------------------------


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    log = tmp_path / "claude-calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(tmp_path / "caf.log"))
    monkeypatch.delenv("FAKE_CLAUDE_VERSION", raising=False)

    def calls():
        lines = log.read_text().splitlines() if log.exists() else []
        return [json.loads(x)["argv"] for x in lines if "-p" in json.loads(x)["argv"]]

    return calls


def test_no_turn_limit_on_the_command_line_or_in_the_lease(tmp_path, fake_claude):
    """Task 0143b: no `limits.max_turns.*` settings, no turn limit in the lease, no turn flag."""
    h = Harness(tmp_path)
    _person(h)
    h.db.create_task(_conv(h), "hello", "mini-worker")
    d = WorkerDaemon(h.worker_cfg(), h.client(MINI_TOKEN))
    d.register()
    d.run_once()
    (argv,) = fake_claude()
    assert not any(a.startswith("--max-") for a in argv)
    assert F.lease_fields(h.db.conn, h.db.task(1), h.db.conversation(_conv(h)))["limits"] == {"kind": "chat"}
    assert not hasattr(WorkerConfig(), "turn_limit")


def test_worker_reports_turns_limit_tools_and_last_message_end_to_end(tmp_path, fake_claude, monkeypatch):
    """Real worker path: the audit hook logs a harbor-mail call, Claude stops at error_max_turns,
    the worker's report reaches the record (tools from its own audit log, no arguments)."""
    monkeypatch.setenv("FAKE_CLAUDE_SUBTYPE", "error_max_turns")
    monkeypatch.setenv("FAKE_CLAUDE_TURNS", "16")
    monkeypatch.setenv("FAKE_CLAUDE_RUN_HOOK", "harbor-mail read --account icloud --id 48213")
    h = Harness(tmp_path)
    _person(h)
    h.db.create_task(_conv(h), REQUEST_411, "mini-worker")
    d = WorkerDaemon(h.worker_cfg(), h.client(MINI_TOKEN))
    d.register()
    assert d.run_once()["status"] == "failed"
    (rec,) = _rows(h)
    # a CLI default or an old session can still stop at its own turn limit: still classified
    assert (rec["cause_class"], rec["turns_used"], rec["turn_limit"]) == ("turn_limit", 16, None)
    assert json.loads(rec["tools_tried"]) == [{"count": 1, "name": "harbor-mail read"}]
    assert rec["last_message"] and rec["last_message"].startswith("fake answer to:")
    assert any("I ran out of steps on this" in t for t in _texts(h))


def test_worker_audit_tools_and_transcript_last_message(tmp_path, monkeypatch):
    log = tmp_path / "audit.jsonl"
    lines = [
        {
            "ts": "2026-10-29T20:00:00.000000Z",
            "task": "411",
            "tool": "Bash",
            "input": {"command": "harbor-mail recent"},
        },
        {
            "ts": "2026-10-29T21:00:01.000000Z",
            "task": "411",
            "tool": "Bash",
            "input": {"command": "harbor-mail recent --days 3"},
        },
        {
            "ts": "2026-10-29T21:00:02.000000Z",
            "task": "412",
            "tool": "Bash",
            "input": {"command": "rm -rf x"},
        },
        {
            "ts": "2026-10-29T21:00:03.000000Z",
            "task": "411",
            "tool": "Bash",
            "input": {"command": "harbor-mail read --id 7"},
        },
    ]
    log.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
    tools, last = RC.audit_tools(log, 411, "2026-10-29T21:00:00.000000Z")
    assert tools == [{"name": "harbor-mail recent", "count": 1}, {"name": "harbor-mail read", "count": 1}]
    assert last == "harbor-mail read"
    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = tmp_path / "conv" / "12"
    cwd.mkdir(parents=True)
    sid = "0f0e0d0c-1111-2222-3333-444455556666"
    tp = RC.transcript_path(cwd, sid)
    tp.parent.mkdir(parents=True)
    tp.write_text(
        "\n".join(
            json.dumps(x)
            for x in (
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "first"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 3000}]}},
                {"type": "user", "message": {"content": "tool result"}},
            )
        )
    )
    assert RC.last_assistant_text(cwd, sid) == "x" * 1000
    assert RC.last_assistant_text(cwd, "../../etc") is None


def test_agent_brief_has_the_same_error_rule_and_open_failures():
    task = {
        "conversation_title": "General",
        "conversation_id": 1,
        "kind": "chat",
        "open_failures": "Open failures: 3.",
    }
    brief = RC.system_brief(task, "mini agent")
    assert "same tool call fails twice with the same error, stop calling it and change approach" in brief
    assert brief.endswith("Open failures: 3.")


@pytest.mark.parametrize("cls", [None, ACT_CLASS, HANDOFF_CLASS])
def test_chat_act_and_run_sessions_get_the_same_error_rule(tmp_path, fake_claude, cls):
    """0117 fix c: the in-run rule reaches the real --append-system-prompt of chat, act and run
    (hand-off) sessions through the lease and the worker."""
    h = Harness(tmp_path)
    _person(h)
    h.db.create_task(_conv(h), "do the thing", "mini-worker", capability_class=cls)
    d = WorkerDaemon(h.worker_cfg(), h.client(MINI_TOKEN))
    d.register()
    d.run_once()
    (argv,) = fake_claude()
    # task 0131: a plain chat turn carries it in the v2 --system-prompt (the persona)
    flag = "--append-system-prompt" if "--append-system-prompt" in argv else "--system-prompt"
    brief = argv[argv.index(flag) + 1]
    assert RC.SAME_ERROR_RULE in brief


def test_open_failures_line_in_the_next_chat_lease(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    _task_411(h, mini)
    h.db.create_task(_conv(h), "why did that fail?", "mini-worker")
    lease = mini.post("/v1/lease/next").json()["task"]
    assert "Open failures in this conversation" in lease["open_failures"]
    assert REQUEST_411[:40] in lease["open_failures"] and SECRET not in lease["open_failures"]
    assert lease["limits"] == {"kind": "chat"}  # task 0143b: the session kind only, no turn limit


# ---- /failures, /failure <n>, the buttons, scope isolation, engine ops, CLI -------------------------------


def _other_scope_record(h: Harness) -> int:
    res = F.record(
        h.db,
        person="andy",
        scope="personal:andy",
        caller="shelly",
        owner="andy",
        origin="chat",
        request="private request of someone else",
        error_text="boom",
    )
    return res.data["failure_id"]


def test_failures_command_and_detail_render_without_personal_content(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    _task_411(h, mini)
    other = _other_scope_record(h)
    asyncio.run(h.send("/failures"))
    asyncio.run(h.gw.flush_outbox())
    listing = h.bot.sent()[-1]["text"]
    assert (
        "Last 1 failed run" in listing and REQUEST_411 in listing and "ran out of steps (8 of 8)" in listing
    )
    assert SECRET not in listing and "someone else" not in listing
    asyncio.run(h.send("/failure 1"))
    asyncio.run(h.gw.flush_outbox())
    sent = h.bot.sent()[-1]
    detail = sent["text"]
    assert "Failure 1" in detail and REQUEST_411 in detail and "harbor-mail recent (2)" in detail
    assert "turn_limit; error_max_turns" in detail and "9 turns of 8" in detail
    assert SECRET not in detail and "48213" not in detail
    buttons = [b["text"] for row in sent["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == ["Retry", "Drop"]
    asyncio.run(h.send(f"/failure {other}"))
    asyncio.run(h.gw.flush_outbox())
    assert h.bot.sent()[-1]["text"].endswith(f"No failure {other} for you.")


def test_show_details_retry_and_drop_buttons(tmp_path, _switches):
    _replan(_switches, False)
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    tid, _ = _task_411(h, mini)
    rec = F.get(h.db, 1)
    desk = h.gw.failures
    text, post = desk.on_tap(AUTH, F.callback("s", rec))
    assert post is not None and post[0].startswith("Failure 1") and SECRET not in post[0]
    assert desk.on_tap(AUTH, F.callback("s", rec)[:-1] + "0")[0] in (
        "That button is no longer valid.",
        "Not for you.",
    )
    assert desk.on_tap(999, F.callback("d", rec))[0] == "Not for you."
    text, post = desk.on_tap(AUTH, F.callback("r", rec))
    # 0117: F2 is merged, so [Retry] is F2's rerun: a new task linked to the original
    assert text == "Queued again." and h.db.task(tid)["status"] == "failed"
    rec = F.get(h.db, 1)
    assert rec["status"] == "rerun" and rec["rerun_task_id"] not in (None, tid)
    assert h.db.task(rec["rerun_task_id"])["parent_task_id"] == tid
    text, _ = desk.on_tap(AUTH, F.callback("d", rec))
    assert text == "Dropped." and F.get(h.db, 1)["status"] == "dropped"
    # through the gateway's callback router: [Show details] posts the record in the chat
    upd = cb_update(h.bot, 77)
    upd.callback_query._unfreeze()
    upd.callback_query.data = F.callback("s", rec)
    asyncio.run(h.gw.flush_outbox())
    n = len(h.bot.sent())
    asyncio.run(h.gw.handle_update(upd))
    asyncio.run(h.gw.flush_outbox())
    assert len(h.bot.sent()) == n + 1
    assert "Failure 1" in h.bot.sent()[-1]["text"]


def test_engine_ops_are_scope_bound(tmp_path):
    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    _task_411(h, mini)
    other = _other_scope_record(h)
    desk = h.service.engine_desk
    for caller in ("shelly", "inky"):
        ctx = CallContext(caller, "personal:owner", "owner", caller, "chat", None, None)
        res = desk.call(ctx, "failure_list", {})
        assert res.status == "ok" and [f["failure_id"] for f in res.data["failures"]] == [1]
        assert "someone else" not in res.text
        got = desk.call(ctx, "failure_get", {"id": 1})
        assert got.status == "ok" and "harbor-mail read (1)" in got.text
        assert "BEGIN UNTRUSTED DATA" in got.text  # error / last message are fenced for the agent
        assert desk.call(ctx, "failure_get", {"id": other}).status == "refused"
    ctx = CallContext("stranger", "personal:owner", "owner", "stranger", "chat", None, None)
    assert desk.call(ctx, "failure_list", {}).status == "refused"
    gctx = CallContext("shelly", "personal:andy", "andy", "shelly", "chat", None, None)
    assert [f["failure_id"] for f in desk.call(gctx, "failure_list", {}).data["failures"]] == [other]


def test_cli_failures_list_and_show(tmp_path, monkeypatch, capsys):
    from agent_harbor import cli

    h = Harness(tmp_path)
    _person(h)
    mini = h.register(MINI_TOKEN)
    _task_411(h, mini)
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    assert cli.main(["failures", "list"]) == 0
    out = capsys.readouterr().out
    assert "1. " in out and REQUEST_411 in out
    assert cli.main(["failures", "show", "1"]) == 0
    out = capsys.readouterr().out
    assert "Failure 1" in out and SECRET in out and "BEGIN UNTRUSTED DATA" in out  # operator: full
    assert cli.main(["failures", "show", "99"]) == 2


def test_record_contract_refuses_unknown_fields_and_is_idempotent(tmp_path):
    h = Harness(tmp_path)
    kw = dict(person="owner", scope="personal:owner", caller="shelly", owner="owner", origin="chat")
    assert not F.record(h.db, **kw, password="x").ok
    a = F.record(
        h.db, **kw, run_id=None, error_subtype="error_max_turns", tools_tried=[{"name": "x", "count": 2}]
    )
    assert (
        a.ok
        and a.data["existing"] is False
        and F.get(h.db, a.data["failure_id"])["cause_class"] == "turn_limit"
    )
    jid, rid = _job(h)
    b = F.record(h.db, **kw, job_id=jid, run_id=rid)
    c = F.record(h.db, **kw, job_id=jid, run_id=rid)
    assert c.data == {"failure_id": b.data["failure_id"], "existing": True}


def test_failure_classify_preview_is_the_record_plus_f2_diagnosis_nothing_acted(
    tmp_path, monkeypatch, capsys, _switches
):
    """0117 fix d: `preview failure_classify --task N` = the record + F2's diagnosis (restricted
    session, faked here), written to the preview file only; the record is untouched, no task,
    rerun or Telegram follows, and the run counts against the engine budget as kind `replan`."""
    from agent_harbor import cli
    from agent_harbor import replan as RP
    from agent_harbor.worker import engine_email as W

    _replan(_switches, False)  # the record stays as F1 wrote it (no F2 owner step queued)
    h = Harness(tmp_path)
    _person(h)
    monkeypatch.setenv("HARBOR_HOME", str(h.cfg.home))
    mini = h.register(MINI_TOKEN)
    tid, _ = _task_411(h, mini)
    (rec0,) = _rows(h)
    out0 = h.db.one("SELECT COUNT(*) FROM outbound_message")[0]
    tasks0 = h.db.one("SELECT COUNT(*) FROM task")[0]
    argv = ["awareness", "preview", "--scope", "personal:owner", "failure_classify", "--task", str(tid)]
    assert cli.main(argv) == 0
    assert "queued preview failure_classify" in capsys.readouterr().out
    c = h.client(MINI_TOKEN)
    reg = {"protocol_version": 1, "hostname": "h", "claude_version": "2.1.311",
           "capabilities": {W.ENGINE_CAPABILITY: True}}
    assert c.post("/v1/register", json=reg).status_code == 200
    lease = c.post("/v1/lease/next").json()["task"]
    eng = lease["engine"]
    assert eng["kind"] == "failure_classify" and eng["model"] != "haiku"
    assert eng["data"]["failure_id"] == rec0["failure_id"]
    assert eng["data"]["record"]["cause_class"] == "turn_limit"
    seen = {}

    def session(cfg, system, prompt, schema, model, timeout_s, tick):
        seen.update(prompt=prompt, schema=schema, model=model)
        return {"decision": "missing_capability", "reason": "no junk tool",
                "spec": {"name": "mail actions", "approval_bound": True}}, 0.03

    monkeypatch.setattr(RP, "SESSION", session)
    monkeypatch.setattr(RP, "MEMORY_GATE", lambda: (True, ""))
    res = W.run_engine_task(None, lease, "mini")
    assert res.ok
    rep = json.loads(res.result)["engine"]
    assert rep["model_run"] is True and rep["cost_usd"] == 0.03
    assert "nothing acted" in rep["text"] and '"decision": "missing_capability"' in rep["text"]
    assert REQUEST_411 in seen["prompt"] and seen["schema"] == RP.SCHEMA  # fenced record, F2's schema
    r = c.post(f"/v1/executions/{lease['execution_id']}/complete",
               json={"fencing_token": lease["fencing_token"], "status": "completed", "result": res.result})
    assert r.status_code == 200, r.text
    (f,) = list((h.cfg.logs_dir / "preview").glob("failure_classify-*.txt"))
    assert "missing_capability" in f.read_text() and f"failure {rec0['failure_id']}" in f.read_text()
    (rec1,) = _rows(h)  # nothing acted on the record
    for k in ("status", "diagnosis", "diagnosis_task_id", "rerun_task_id", "build_task_id", "next_action"):
        assert rec1[k] == rec0[k], k
    assert h.db.one("SELECT COUNT(*) FROM task")[0] == tasks0 + 1  # only the preview step itself
    assert h.db.one("SELECT COUNT(*) FROM outbound_message")[0] == out0
    assert h.db.one("SELECT kind FROM engine_usage")[0] == "replan"
