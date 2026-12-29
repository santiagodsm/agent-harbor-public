"""Task 0131 (WP2, CHAT_EXPERIENCE_DESIGN 3.3, 3.4, 3.7): chat prompt v2, tool manuals as skills,
topic timeline and shared history, plain-language errors, chat in the alerts topic, "try again".

Acceptance (night handoff 2026-11-15 section 3): chat runs use --system-prompt; system text < 6k
characters + profile + 2.5k awareness; the timeline block is present on resumed sessions; no
"phase 1" text anywhere in the prompts."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, Harness

from agent_harbor import chat_retry, chat_timeline, failures, prompts
from agent_harbor.awareness import brief as BR
from agent_harbor.awareness import switches as SW
from agent_harbor.worker import chat_prompt, runner_claude
from agent_harbor.worker.context import OTHER_CHATS_TITLE, TIMELINE_TITLE, build_context
from agent_harbor.worker.daemon import WorkerDaemon

MINI = "mini-worker"
LONG_MANUAL = (
    "Owner's mail on the Mac mini (Apple Mail). YOU CAN SEND EMAIL: never tell Owner you cannot. "
    + "Read: harbor-mail recent lists headers. " * 60
)


@pytest.fixture
def v2_switches(_awareness_switches_legacy):
    """The conftest file with this package's switches (and replan) ON again."""
    p = _awareness_switches_legacy
    data = json.loads(p.read_text())
    for k in ("chat_prompt_v2", "topic_timeline", "replan"):
        data.pop(k, None)
    p.write_text(json.dumps(data))
    SW.set_path(p)
    return p


def set_switch(path: Path, key: str, value: bool) -> None:
    data = json.loads(path.read_text())
    data[key] = value
    path.write_text(json.dumps(data))
    SW.set_path(path)  # re-read now (mtime may not move within the same tick)


@pytest.fixture
def fake_log(tmp_path, monkeypatch):
    log = tmp_path / "claude-calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.delenv("FAKE_CLAUDE_VERSION", raising=False)

    def calls():
        if not log.exists():
            return []
        return [json.loads(x) for x in log.read_text().splitlines() if '"-p"' in x]

    return calls


def catalog(root: Path) -> Path:
    """A catalog with one command-line tool (a long manual) for Shelly."""
    d = root / "tools" / "mail"
    (d / "bin").mkdir(parents=True)
    (d / "manifest.json").write_text(
        json.dumps(
            {"name": "mail", "description": LONG_MANUAL, "version": "1.0.0", "type": "cli",
             "enabled": True, "agents": ["shelly", "mini-worker"], "cli": {"path": "bin"}}
        )
    )
    return root


def worker(h: Harness, tmp_path: Path) -> WorkerDaemon:
    cfg = h.worker_cfg(agent_name="shelly", catalog_dir=catalog(tmp_path / "catalog"))
    d = WorkerDaemon(cfg, h.client(MINI_TOKEN))
    d.register()
    return d


def flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


# ---- 3.3 the prompt --------------------------------------------------------------------------------


async def test_chat_turn_uses_system_prompt_snapshot_off_and_stdin(tmp_path, fake_log, v2_switches):
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, tmp_path)
    await h.send("what is on my calendar?", thread_id=topics["mac_mini"])
    assert w.run_once()["status"] == "completed"
    (call,) = fake_log()
    a = call["argv"]
    assert "--append-system-prompt" not in a
    assert flag(a, "--system-prompt-snapshot") == "off"
    system = flag(a, "--system-prompt")
    # the prompt is on stdin, not on the command line; his message ends it
    assert call["stdin"] is not None and call["stdin"].rstrip().endswith("what is on my calendar?")
    assert a.count("what is on my calendar?") == 0 or a[a.index("-p") + 1] == call["stdin"]
    assert chat_prompt.TURN_BEGIN in call["stdin"] and chat_prompt.TURN_END in call["stdin"]
    assert "Tools available now: mail" in call["stdin"]
    assert chat_prompt.CAPABILITY_SLOT not in call["stdin"]
    # persona + tool index, under 6k; the long manual is NOT in the prompt but staged as a skill
    assert len(system) < chat_prompt.SYSTEM_MAX_CHARS
    assert "You are Mac mini agent Shelly, Owner's personal assistant" in system
    assert "- mail: Owner's mail on the Mac mini" in system
    assert "YOU CAN SEND EMAIL" in system and LONG_MANUAL[200:300] not in system + call["stdin"]
    assert "mail-manual" in call["skills"]
    # the session folder (with the staged manual) is gone after the run
    assert not any((tmp_path / "worker-state" / "sessions").glob("task-*"))


def test_system_size_with_profile_and_awareness_caps(tmp_path):
    task = {
        "task_id": 7, "kind": "chat", "limits": {"kind": "chat", "max_turns": 15},
        "conversation_id": 1, "conversation_title": "General", "prompt": "hola",
        "profile": "P" * 3500, "awareness": "A. who\n" + ("x" * 300 + "\n") * 30,
    }
    system = chat_prompt.system_prompt(task, "🐢 Shelly")
    sz = chat_prompt.sizes(system, task)
    assert sz["system_without_profile"] < chat_prompt.SYSTEM_MAX_CHARS and sz["profile"] == 3502
    turn = chat_prompt.turn_message(task, "")
    aw = turn.split(chat_prompt.CAPABILITY_SLOT)[1].split(chat_prompt.TURN_END)[0].strip()
    assert len(aw) <= chat_prompt.AWARENESS_MAX_CHARS


def test_capped_awareness_closes_the_notes_fence():
    text = "A. you\n" + BR.DATA_BEGIN + "\n" + ("- note " + "y" * 200 + "\n") * 30 + BR.DATA_END
    out = chat_prompt.cap_awareness(text)
    assert out.endswith(BR.DATA_END) and len(out) <= chat_prompt.AWARENESS_MAX_CHARS + len(BR.DATA_END) + 1


def test_awareness_brief_is_2500_for_chat_v2(tmp_path, v2_switches):
    h = Harness(tmp_path)
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO profile_person (person, telegram_user_id, created_at) VALUES ('owner', ?, ?)",
            (AUTH, h.db.now()),
        )
    from agent_harbor.awareness import memory as M

    with h.db.tx() as c:
        for i in range(40):
            M.add(c, person="owner", scope="personal:owner", subject=f"fact {i}",
                  text=f"fact number {i} " + "z" * 200, kind="fact", trust="stated", importance=2,
                  source_kind="chat", source_ref=f"t{i}", created_by="test")
    h.db.register_agent(MINI, MINI, "h", "darwin", 1, "2.1.311", {})
    conv = int(h.db.conversation_for(AUTH, None, None, "General", MINI)["conversation_id"])
    h.db.create_task(conv, "hello", MINI)
    lease = h.db.lease_next(MINI, 600)
    assert lease["awareness"] and len(lease["awareness"]) <= BR.CHAT_V2_TOTAL
    assert "A. You are" in lease["awareness"]


async def test_switch_off_restores_the_append_brief(tmp_path, fake_log, v2_switches):
    set_switch(v2_switches, "chat_prompt_v2", False)
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, tmp_path)
    await h.send("hi", thread_id=topics["mac_mini"])
    w.run_once()
    (call,) = fake_log()
    assert "--append-system-prompt" in call["argv"] and "--system-prompt" not in call["argv"]
    assert call["stdin"] is None and call["argv"][call["argv"].index("-p") + 1] == "hi"


def test_only_plain_chat_turns_use_v2(v2_switches):
    base = {"kind": "chat", "limits": {"kind": "chat"}}
    assert chat_prompt.use_v2(base)
    assert not chat_prompt.use_v2({**base, "limits": {"kind": "act"}})
    assert not chat_prompt.use_v2({**base, "engine": {"mode": "preview"}})
    assert chat_prompt.use_v2({**base, "engine": {"ticket": "t"}})  # chat leases carry a ticket
    assert not chat_prompt.use_v2({"kind": "dev", "limits": {"kind": "chat"}})
    assert not chat_prompt.use_v2({"kind": "chat"})  # no limits: an engine/preview step


def test_no_phase_one_text_in_any_prompt(tmp_path):
    texts = [prompts.persona_template(), runner_claude._base_brief(
        {"conversation_title": "General", "conversation_id": 1}, "🐢 Shelly"
    ), chat_retry.TRY_AGAIN_NOTE, chat_prompt.capability_line(object())]
    from agent_harbor.worker import session

    texts.append(session.BUILD_TOOLS_BRIEF)
    root = Path(prompts.__file__).resolve().parents[2]
    for m in (root / "tools").glob("*/manifest.json"):
        texts.append(json.loads(m.read_text()).get("description", ""))
    for t in texts:
        assert not re.search(r"phase[ -]?1|read[- ]only phase", t, re.IGNORECASE), t[:120]


def test_tool_summary_keeps_the_you_can_sentence_and_access_note():
    s = chat_prompt.summary(LONG_MANUAL + " ACCESS NOW (Owner's setting): mail is read only.")
    assert s.startswith("Owner's mail on the Mac mini (Apple Mail).")
    assert "YOU CAN SEND EMAIL" in s and s.endswith("mail is read only.")
    assert len(s.split(" ACCESS NOW")[0]) <= chat_prompt.SUMMARY_MAX + 3


# ---- 3.4 timeline ----------------------------------------------------------------------------------


async def test_timeline_on_resumed_session_and_cursor_advances(tmp_path, fake_log, v2_switches):
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, tmp_path)
    t = topics["mac_mini"]
    await h.send("first question", thread_id=t)
    w.run_once()
    await h.gw.flush_outbox()
    # posted in the topic while the model was not running: a card (no conversation id) and a note
    card = h.db.enqueue_outbound(AUTH, t, "🐬 Pilot: Reminder: pay Acme Insurance today", kind="matter:1")
    conv = h.db.conversation_for(AUTH, t, "mac_mini", "Mac mini", MINI)
    h.service.reply(AUTH, t, "🐬 Pilot: Inky finished the backup check", conv["conversation_id"])
    await h.gw.flush_outbox()
    await h.send("pagado", thread_id=t)
    w.run_once()
    second = fake_log()[-1]
    assert "--resume" in second["argv"]
    body = second["stdin"]
    assert TIMELINE_TITLE in body
    assert "Reminder: pay Acme Insurance today" in body and "Inky finished the backup check" in body
    assert "first question" not in body.split(TIMELINE_TITLE)[1].split(chat_prompt.TURN_END)[0]
    assert "fake answer to" not in body  # its own earlier reply is not repeated
    row = h.db.conversation(conv["conversation_id"])
    assert row["model_seen_outbound_id"] >= card
    await h.gw.flush_outbox()
    await h.send("thanks", thread_id=t)
    w.run_once()
    assert TIMELINE_TITLE not in fake_log()[-1]["stdin"]  # nothing new since the last reply


async def test_cross_thread_only_in_general(tmp_path, fake_log, v2_switches):
    h = Harness(tmp_path)
    topics = await h.start()
    w = worker(h, tmp_path)
    await h.send("plan the trip to Austin", thread_id=topics["mac_mini"])
    w.run_once()
    await h.gw.flush_outbox()
    await h.send("anything new?", thread_id=topics["all_agents"])
    w.run_once()
    general = fake_log()[-1]["stdin"]
    assert OTHER_CHATS_TITLE in general and "[Mac mini]" in general
    assert "plan the trip to Austin" in general
    await h.send("and here?", thread_id=topics["mac_mini"])
    w.run_once()
    assert OTHER_CHATS_TITLE not in fake_log()[-1]["stdin"]


def test_timeline_rendering_caps_and_counts_earlier():
    items = [{"at": f"2026-11-15T10:{i:02d}:00Z", "who": "🐬 Pilot", "text": "n" * 500} for i in range(12)]
    ctx = build_context(
        {"task_id": 3, "prompt": "hi", "context": {"conversation_id": 9, "timeline": {
            "items": items, "earlier": 5, "upto": {"message_id": 40, "outbound_id": 12}}}},
        resuming=True, session_id="s-1", brief_in_prompt=True,
    )
    block = ctx.text.split(TIMELINE_TITLE)[1]
    assert "earlier posts not shown" in block and len(block) < 4300
    assert ctx.report()["timeline"] == {"message_id": 40, "outbound_id": 12}
    assert "Task brief" not in ctx.text  # v2: his message is on stdin, not repeated here
    assert any(p["source_ref"].startswith("timeline:") for p in ctx.provenance)


def test_advance_never_moves_back_or_past_existing_rows(tmp_path):
    h = Harness(tmp_path)
    conv = h.db.conversation_for(AUTH, 5, "mac_mini", "Mac mini", MINI)
    cid = conv["conversation_id"]
    m = h.db.add_message(cid, "in", "user", "x")
    with h.db.tx() as c:
        assert chat_timeline.advance(c, cid, {"message_id": m + 99, "outbound_id": 0})
    assert h.db.conversation(cid)["model_seen_message_id"] == m
    with h.db.tx() as c:
        chat_timeline.advance(c, cid, {"message_id": 1, "outbound_id": 0})
    assert h.db.conversation(cid)["model_seen_message_id"] == m


# ---- 3.7 plain errors, alerts topic, try again -------------------------------------------------------


def test_raw_errors_become_plain(v2_switches):
    raw = "🐢 Shelly: claude reported an error (error_max_turns)"
    assert failures.looks_raw_error(raw)
    assert failures.scrub_reply(raw) == "I ran out of steps before finishing. Continue where I left off?"
    tb = "Traceback (most recent call last):\n  File x"
    assert failures.scrub_reply(tb) == failures.PLAIN["unknown"][0]
    long_answer = "Here is what that Python error means. " * 30 + "Traceback (most recent call last)"
    assert failures.scrub_reply(long_answer) == long_answer  # a real answer quoting one passes
    rec = {"cause_class": "turn_limit", "task_id": 4, "failure_id": 2, "scope": "s", "created_at": "t"}
    text, markup = failures.plain_message(rec, "es")
    assert text.startswith("Se me acabaron los pasos") and markup["inline_keyboard"][0][0]["text"] == "Sigue"
    assert failures.guess_lang("otra vez por favor") == "es" and failures.guess_lang("try again") == "en"


def test_reply_path_refuses_raw_error_text(tmp_path, v2_switches):
    h = Harness(tmp_path)
    oid = h.service.reply(AUTH, None, "🐢 Shelly: claude exited 1 without JSON output: x", None, None, MINI)
    text = h.db.one("SELECT text FROM outbound_message WHERE id=?", (oid,))["text"]
    assert "exited" not in text and "Shelly" in text and "try again" in text
    assert failures.failed_reply(h.service, {"execution_id": 999}, "error_during_execution")[0] == (
        failures.PLAIN["unknown"][0]
    )


async def test_alerts_topic_is_a_chat_turn(tmp_path, v2_switches):
    h = Harness(tmp_path)
    topics = await h.start()
    await h.send("what was that alert about?", thread_id=topics["alerts"])
    assert h.db.one("SELECT COUNT(*) FROM task WHERE kind='chat'")[0] == 1
    set_switch(v2_switches, "chat_prompt_v2", False)
    await h.send("and this one?", thread_id=topics["alerts"])
    assert h.db.one("SELECT COUNT(*) FROM task WHERE kind='chat'")[0] == 1  # refused as before


def _failure(h: Harness, task_id: int, cid: int, **cols) -> int:
    with h.db.tx() as c:
        res = failures.record(
            c, person="owner", scope="personal:owner", caller=MINI, owner="owner", origin="chat",
            task_id=task_id, conversation_id=cid, cause_class=cols.pop("cause_class", "missing_capability"),
            request="make me a pdf of this", **cols,
        )
    return int(res.data["failure_id"])


async def test_try_again_after_missing_capability_starts_replan(tmp_path, v2_switches, monkeypatch):
    h = Harness(tmp_path)
    topics = await h.start()
    t = topics["mac_mini"]
    await h.send("make me a pdf of this", thread_id=t)
    first = h.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    _failure(h, first["task_id"], first["conversation_id"])
    from agent_harbor import replan

    started = []
    monkeypatch.setattr(
        replan, "start_diagnosis", lambda co, rec, **kw: started.append(rec["failure_id"]) or "diagnose"
    )
    await h.send("otra vez", thread_id=t)
    assert started and h.db.one("SELECT COUNT(*) FROM task")[0] == 1  # no new chat turn
    line = h.db.one("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")["text"]
    assert "construir lo que falta" in line


async def test_try_again_without_such_failure_is_a_turn_told_to_recheck(tmp_path, v2_switches):
    h = Harness(tmp_path)
    topics = await h.start()
    t = topics["mac_mini"]
    await h.send("send the email", thread_id=t)
    await h.send("try again", thread_id=t)
    last = h.db.one("SELECT prompt FROM task ORDER BY task_id DESC LIMIT 1")["prompt"]
    assert chat_retry.TRY_AGAIN_NOTE in last and last.rstrip().endswith("try again")
    assert not chat_retry.is_try_again("try again with the other account")


async def test_try_again_while_replan_works_says_so_once(tmp_path, v2_switches):
    h = Harness(tmp_path)
    topics = await h.start()
    t = topics["mac_mini"]
    await h.send("make me a pdf", thread_id=t)
    first = h.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    _failure(h, first["task_id"], first["conversation_id"], status="diagnosing")
    await h.send("retry", thread_id=t)
    assert h.db.one("SELECT COUNT(*) FROM task")[0] == 1
    assert "Already on it" in h.db.one("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")["text"]
