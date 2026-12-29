"""Task 0033 (night 1 W1): the Ask-the owner tool and the risky-actions hook.

Covers: the question policy (no secrets), the MCP server, parking (lease released at once), the
Pilot question with buttons, answers by button and by text (only the owner, hash-bound, single use),
resume from the parked Claude session, approvals as single-use grants, expiry, the risky-actions
hook in log and block mode (also under bypassPermissions), and a full worker run with a fake
claude that really calls the ask MCP server through --mcp-config.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from phase1_helpers import AUTH, MINI_TOKEN, STRANGER, Harness
from telegram import Update

from agent_harbor import ask
from agent_harbor.worker import ask_park, risky_hook, session
from agent_harbor.worker.daemon import WorkerDaemon

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "tools" / "ask" / "server.py"
RULES = ROOT / "config" / "risky-actions.json"


# ---- helpers ---------------------------------------------------------------------------------------


def callback(h: Harness, data: str, user: int = AUTH) -> Update:
    uid = h.next_uid()
    return Update.de_json(
        {
            "update_id": uid,
            "callback_query": {
                "id": f"cb{uid}",
                "chat_instance": "ci",
                "data": data,
                "from": {"id": user, "is_bot": False, "first_name": "U"},
                "message": {"message_id": 5, "date": 0, "chat": {"id": user, "type": "private"}, "text": "x"},
            },
        },
        h.bot,
    )


def message(h: Harness, text: str, thread: int, reply_to: int | None = None) -> Update:
    uid = h.next_uid()
    m = {
        "message_id": uid + 10,
        "date": 0,
        "text": text,
        "chat": {"id": AUTH, "type": "private"},
        "from": {"id": AUTH, "is_bot": False, "first_name": "U"},
        "message_thread_id": thread,
        "is_topic_message": True,
        "reply_to_message": {
            "message_id": reply_to if reply_to is not None else thread,
            "date": 0,
            "chat": {"id": AUTH, "type": "private"},
            "text": "x",
        },
    }
    return Update.de_json({"update_id": uid, "message": m}, h.bot)


ASK = {
    "question": "Which date should I book the dentist for?",
    "options": ["Monday", "Tuesday"],
    "allow_free_text": True,
    "kind": "question",
    "why": "Both are free in your calendar.",
    "caller": "shelly",
    "scope": "personal",
}


async def parked_task(
    h: Harness, ask_body: dict | None = None, session_id: str = "sess-1", hook_session: str | None = None
):
    """A chat task in the Mac mini topic whose run asked a question. Returns (task_id, client, thread).
    hook_session: the session id the risky hook recorded (ask.session_id), if not the run's."""
    topics = await h.start()
    thread = topics["mac_mini"]
    await h.send("book the dentist", thread_id=thread)
    c = h.register(MINI_TOKEN)
    lease = c.post("/v1/lease/next").json()["task"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    r = c.post(
        f"/v1/executions/{eid}/complete",
        json={
            "fencing_token": fence,
            "status": "completed",
            "result": "Waiting for Owner's answer.",
            "session_id": session_id,
            "ask": dict(ask_body or ASK, session_id=hook_session or session_id),
        },
    )
    assert r.status_code == 200, r.text
    await h.gw.flush_outbox()
    return lease["task_id"], c, thread


def the_ask(h: Harness):
    return h.db.one("SELECT * FROM ask_request ORDER BY ask_id DESC LIMIT 1")


def btn(markup_json: str, label: str) -> str:
    rows = json.loads(markup_json)["inline_keyboard"]
    return next(b["callback_data"] for row in rows for b in row if b["text"] == label)


# ---- policy ----------------------------------------------------------------------------------------


def test_policy_refuses_secrets_and_allows_normal_questions():
    ok = ask.check_request(
        "Monday or Tuesday for the dentist?", ["Monday", "Tuesday"], True, "question", None
    )
    assert ok is None
    # asking for a secret: refused, even with buttons only
    assert "never ask" in ask.check_request("What is your bank password?", ["skip"], False, "question", None)
    assert "never ask" in ask.check_request("Dame la contraseña del router", [], True, "question", None)
    assert "never ask" in ask.check_request("Please send me the 2FA code", [], True, "question", None)
    # mentions a secret with free text: refused (the answer could carry it); buttons only: fine
    assert "free-text" in ask.check_request("Should I rotate the API key?", [], True, "question", None)
    assert ask.check_request("Should I rotate the API key?", ["Yes", "No"], False, "question", None) is None
    # approvals need the exact action
    assert "action.text" in ask.check_request("Send it?", [], False, "approval", None)
    assert ask.check_request("Send it?", [], False, "approval", {"tool": "Bash", "text": "x"}) is None
    assert "empty" in ask.check_request("  ", [], True, "question", None)


@pytest.mark.parametrize(
    "q",
    [
        "Please send me the code you got by SMS",
        "Dame el código que te llegó",
        "What's the token?",
        "Pásame tus datos de acceso",
        "Enter the verification code",
        "Read me the 6-digit code",
        "¿Cuál es el código de verificación?",
        "What is the OTP?",
        "Necesito tus credenciales",
    ],
)
def test_policy_refuses_code_and_login_requests_even_with_buttons(q):
    """Review fix 6 (English and Spanish)."""
    assert "never ask" in ask.check_request(q, ["Yes", "No"], False, "question", None)


@pytest.mark.parametrize(
    "q",
    [
        "Do you have the login details?",
        "Should I keep the credentials in 1Password?",
        "¿Guardo los datos de acceso?",
        "Is 2FA on for the bank?",
        "Should I store the credenciales?",
    ],
)
def test_policy_mentions_of_logins_take_buttons_only(q):
    assert "free-text" in ask.check_request(q, [], True, "question", None)
    assert ask.check_request(q, ["Yes", "No"], False, "question", None) is None


def test_policy_normal_code_questions_still_allowed():
    for q in ("Should I refactor this code?", "Tell me if the code looks right", "Can I log in to the site?"):
        assert ask.check_request(q, [], True, "question", None) is None, q


def test_digit_answer_to_a_code_question_is_a_secret():
    assert ask.looks_like_secret("123456", "Which code did you get?")
    assert ask.looks_like_secret("123 456", "¿Qué código te llegó?")
    assert ask.looks_like_secret("4821", "Did the login work?")
    assert not ask.looks_like_secret("1234", "Monday or Tuesday?")
    assert not ask.looks_like_secret("123", "Which code?")  # too short to be a code


async def test_digit_reply_to_a_code_question_is_not_stored_or_relayed(tmp_path):
    h = Harness(tmp_path)
    body = dict(ASK, question="Did the login page show a code?", options=[], allow_free_text=True)
    tid, _, thread = await parked_task(h, body)
    assert the_ask(h)["status"] == "pending"
    await h.gw.handle_update(message(h, "482913", thread))
    assert the_ask(h)["status"] == "pending" and the_ask(h)["answer"] is None
    assert not h.db.query("SELECT 1 FROM message WHERE text LIKE '%482913%'")
    assert "not sent" in h.bot.sent()[-1]["text"]


def test_secret_looking_answers_are_detected():
    assert ask.looks_like_secret("sk-" + "ant-" + "a1B2" * 8)  # built at runtime (secret scan)
    assert ask.looks_like_secret("Zq8" + "x7Lm2Pw9Rt4Kd6Nf")
    assert not ask.looks_like_secret("Tuesday at 10, please")
    assert not ask.looks_like_secret("yes")


# ---- MCP server ------------------------------------------------------------------------------------


def _mcp(env: dict, calls: list[dict]) -> list[dict]:
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}]
    msgs.append({"jsonrpc": "2.0", "method": "notifications/initialized"})
    msgs.append({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    for i, args in enumerate(calls):
        msgs.append(
            {
                "jsonrpc": "2.0",
                "id": 10 + i,
                "method": "tools/call",
                "params": {"name": "ask_owner", "arguments": args},
            }
        )
    p = subprocess.run(
        [sys.executable, "-I", str(SERVER)],
        input="".join(json.dumps(m) + "\n" for m in msgs),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert p.returncode == 0, p.stderr
    return [json.loads(line) for line in p.stdout.splitlines()]


def test_mcp_server_writes_one_question_and_says_strictly_necessary(tmp_path):
    f = tmp_path / "ask-1.json"
    env = {**os.environ, "HARBOR_ASK_FILE": str(f)}
    out = _mcp(
        env,
        [
            {"question": "What is the wifi password?", "allow_free_text": True},
            {"question": "Monday or Tuesday?", "options": ["Monday", "Tuesday"]},
            {"question": "And the time?"},
        ],
    )
    assert out[0]["result"]["serverInfo"]["name"] == "agent-harbor-ask"
    tool = out[1]["result"]["tools"][0]
    assert tool["name"] == "ask_owner" and "ONLY when strictly necessary" in tool["description"]
    assert "Never ask for passwords" in tool["description"]
    refused, sent, second = (m["result"] for m in out[2:])
    assert refused["isError"] and "secret" in refused["content"][0]["text"]
    assert not sent["isError"] and "parked" in sent["content"][0]["text"]
    assert second["isError"] and "only one question" in second["content"][0]["text"]
    body = json.loads(f.read_text())
    assert body["question"] == "Monday or Tuesday?" and body["options"] == ["Monday", "Tuesday"]
    assert oct(f.stat().st_mode & 0o777) == "0o600"


def test_mcp_server_without_ask_file_is_not_available(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "HARBOR_ASK_FILE"}
    out = _mcp(env, [{"question": "Monday?"}])
    res = out[-1]["result"]
    assert res["isError"] and "not available" in res["content"][0]["text"]


# ---- park, post, answer, resume --------------------------------------------------------------------


async def test_ask_parks_the_task_releases_the_worker_and_posts_buttons(tmp_path):
    h = Harness(tmp_path)
    tid, c, thread = await parked_task(h)
    t = h.db.task(tid)
    assert t["status"] == "waiting_for_approval"
    assert h.db.executions_for_task(tid)[-1]["status"] == "completed"  # lease released at once
    assert c.post("/v1/lease/next").json().get("task") is None  # nothing to run: the worker is free
    q = h.bot.sent()[-1]
    assert q["message_thread_id"] == thread and "Pilot" in q["text"] and "asks: Which date" in q["text"]
    labels = [b["text"] for row in q["reply_markup"].to_dict()["inline_keyboard"] for b in row]
    assert labels == ["Monday", "Tuesday", "Stop the task"]
    a = the_ask(h)
    assert a["status"] == "pending" and a["session_id"] == "sess-1" and a["agent_id"] == "mini-worker"
    # the model's "waiting" line is not posted as a reply
    assert not any("Waiting for Owner" in m["text"] for m in h.bot.sent())


async def test_button_answer_resumes_the_same_session_once(tmp_path):
    h = Harness(tmp_path)
    tid, c, thread = await parked_task(h)
    data = btn(h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0], "Tuesday")
    await h.gw.handle_update(callback(h, data))
    assert h.db.task(tid)["status"] == "queued"
    assert the_ask(h)["status"] == "answered" and the_ask(h)["answer"] == "Tuesday"
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["task_id"] == tid and lease["session_id"] == "sess-1"
    assert (
        "His answer: Tuesday" in lease["prompt"]
        and "original request was:\nbook the dentist" in lease["prompt"]
    )
    assert "rollover" not in lease
    # delivered only when the resumed run's outcome is recorded (review fix 5)
    assert the_ask(h)["status"] == "answered" and the_ask(h)["resumed_execution_id"] == lease["execution_id"]
    # single use: the same button again does nothing
    await h.gw.handle_update(callback(h, data))
    answers = [d for e, d in h.bot.calls if e == "answerCallbackQuery"]
    assert "one answer" in answers[-1]["text"]
    # the question message lost its buttons and shows the answer
    edits = [d for e, d in h.bot.calls if e == "editMessageText"]
    assert edits and "Answered: Tuesday" in edits[-1]["text"] and edits[-1].get("reply_markup") is None


async def test_lost_resumed_run_keeps_the_answer_and_grant_for_retry(tmp_path):
    """Review fix 5: the answer (and an approval grant) survive a resumed run that is lost before
    it reports; they are consumed when a run's completion is recorded."""
    h = Harness(tmp_path)
    body = {
        "question": "Send this reply to the school?",
        "kind": "approval",
        "action": {"tool": "Bash", "text": "osascript send-reply.scpt 42", "summary": "reply"},
        "caller": "shelly",
        "scope": "personal",
    }
    tid, c, _ = await parked_task(h, body)
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    first = c.post("/v1/lease/next").json()["task"]
    assert first["ask_grant"] and the_ask(h)["status"] == "answered"
    # the run is lost: the lease expires, the task goes to reconciling, the owner retries it
    h.clock.advance(3600)
    h.service.maintenance()
    assert h.db.task(tid)["status"] in ("reconciling", "failed"), h.db.task(tid)["status"]
    assert h.db.retry_task(tid, actor=f"telegram:{AUTH}")[0]
    second = c.post("/v1/lease/next").json()["task"]
    assert second["task_id"] == tid and "APPROVED" in second["prompt"]
    assert second["ask_grant"]["action_hash"] == the_ask(h)["action_hash"]
    assert the_ask(h)["resumed_execution_id"] == second["execution_id"]
    eid, fence = second["execution_id"], second["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    r = c.post(
        f"/v1/executions/{eid}/complete", json={"fencing_token": fence, "status": "failed", "error": "boom"}
    )
    assert r.status_code == 200, r.text
    assert the_ask(h)["status"] == "resumed"  # recorded (even as failed): delivered once


async def test_park_prefers_the_session_the_hook_recorded(tmp_path):
    """Review fix 11."""
    h = Harness(tmp_path)
    await parked_task(h, session_id="sess-report", hook_session="sess-hook")
    assert the_ask(h)["session_id"] == "sess-hook"


async def test_only_owner_and_the_exact_hash_can_answer(tmp_path):
    h = Harness(tmp_path)
    tid, _, _ = await parked_task(h)
    a = the_ask(h)
    data = ask.callback(a["ask_id"], "o0", a["payload_hash"])
    # a stranger never reaches the desk (gateway lock) and the desk refuses him too
    await h.gw.handle_update(callback(h, data, user=STRANGER))
    note, ok = h.service.asks.answer(STRANGER, STRANGER, "private", a["ask_id"], "o0", a["payload_hash"][:12])
    assert (note, ok) == ("Not allowed.", False)
    # a button bound to another payload (hash prefix differs) is refused
    wrong = ask.callback(a["ask_id"], "o0", "0" * 64)
    await h.gw.handle_update(callback(h, wrong))
    assert the_ask(h)["status"] == "pending" and h.db.task(tid)["status"] == "waiting_for_approval"
    # a tampered row (question changed after posting) no longer matches its own hash
    with h.db.tx() as c:
        c.execute("UPDATE ask_request SET question='Something else?' WHERE ask_id=?", (a["ask_id"],))
    await h.gw.handle_update(callback(h, data))
    assert the_ask(h)["status"] == "pending"
    rows = h.db.query("SELECT result, metadata FROM audit_event WHERE operation='ask.answer'")
    assert [r["result"] for r in rows].count("rejected") >= 3


async def test_free_text_reply_answers_and_secret_is_never_relayed(tmp_path):
    h = Harness(tmp_path)
    tid, c, thread = await parked_task(h)
    qid = h.db.one("SELECT telegram_message_id FROM outbound_message WHERE kind='ask'")[0]
    secret = "Zq8" + "x7Lm2Pw9Rt4Kd6Nf"
    await h.gw.handle_update(message(h, secret, thread, reply_to=qid))
    assert the_ask(h)["status"] == "pending"
    assert not h.db.query("SELECT 1 FROM message WHERE text LIKE ?", (f"%{secret}%",))
    assert "not sent" in h.bot.sent()[-1]["text"]
    # a plain message in the topic answers the only pending question
    await h.gw.handle_update(message(h, "Thursday after 4pm works", thread))
    a = the_ask(h)
    assert a["status"] == "answered" and a["answer"] == "Thursday after 4pm works"
    assert h.db.task(tid)["status"] == "queued"
    # it did not become a new task
    assert h.db.one("SELECT COUNT(*) FROM task")[0] == 1
    lease = c.post("/v1/lease/next").json()["task"]
    assert "His answer: Thursday after 4pm works" in lease["prompt"]


async def test_coordinator_refuses_a_password_question_from_the_worker(tmp_path):
    h = Harness(tmp_path)
    body = dict(ASK, question="What is your iCloud password?", options=[])
    tid, _, thread = await parked_task(h, body)
    assert h.db.task(tid)["status"] == "completed"  # not parked: the normal reply went out
    assert h.db.one("SELECT COUNT(*) FROM ask_request")[0] == 0
    texts = [m["text"] for m in h.bot.sent()]
    assert any("refused" in t and "secret" in t for t in texts)


async def test_stop_button_cancels_and_expiry_fails_the_task(tmp_path):
    h = Harness(tmp_path)
    tid, _, _ = await parked_task(h)
    a = the_ask(h)
    await h.gw.handle_update(callback(h, ask.callback(a["ask_id"], "x", a["payload_hash"])))
    assert h.db.task(tid)["status"] == "cancelled" and the_ask(h)["status"] == "cancelled"

    h2 = Harness(tmp_path / "two")
    tid2, _, _ = await parked_task(h2)
    h2.clock.advance(ask.DEFAULT_TTL_S + 1)
    h2.service.maintenance()
    assert h2.db.task(tid2)["status"] == "failed" and the_ask(h2)["status"] == "expired"


async def test_approval_is_a_single_use_grant_for_the_exact_action(tmp_path):
    h = Harness(tmp_path)
    body = {
        "question": "Send this reply to the school?",
        "kind": "approval",
        "action": {"tool": "Bash", "text": "osascript send-reply.scpt 42", "summary": "reply to the school"},
        "caller": "shelly",
        "scope": "personal",
    }
    tid, c, _ = await parked_task(h, body)
    a = the_ask(h)
    assert a["free_text"] == 0 and a["action_hash"] == ask.action_hash("Bash", "osascript send-reply.scpt 42")
    assert a["action_hash"] == risky_hook.action_hash("Bash", "osascript send-reply.scpt 42")
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    assert "osascript send-reply.scpt 42" in h.bot.sent()[-1]["text"]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["ask_grant"]["action_hash"] == a["action_hash"] and "APPROVED" in lease["prompt"]


# ---- risky-actions hook ----------------------------------------------------------------------------


def _hook(tmp: Path, event: dict, rules: Path = RULES, **kw) -> tuple[int, str, Path, Path]:
    log, matches = tmp / "audit.jsonl", tmp / "risky.jsonl"
    argv = ["--rules", str(rules), "--log", str(log), "--matches", str(matches), "--agents", "shelly"]
    for k, v in kw.items():
        argv += ["--" + k.replace("_", "-"), str(v)]
    p = subprocess.run(
        [sys.executable, "-I", risky_hook.__file__, *argv],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return p.returncode, p.stderr, log, matches


def bash(cmd: str) -> dict:
    return {
        "session_id": "s1",
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "permission_mode": "bypassPermissions",
        "hook_event_name": "PreToolUse",
    }


def test_template_has_the_eight_items_in_log_mode_and_they_match():
    rules, warnings = risky_hook.load_rules(str(RULES))
    # the eight PA 4.2 items log; task 0063 adds block rule 3-drive-delete-move; task 0065 added
    # block-mode rules 9-11 (tests/test_chat_mail_send.py); task 0110 (B2) adds block rule
    # 2-browser-spend for every agent (tests/test_browser_b2.py)
    rules = [r for r in rules if r["id"][0].isdigit() and int(r["id"].split("-")[0]) <= 8]
    rules = [r for r in rules if r["id"] != "2-browser-spend"]
    assert not warnings and len(rules) == 9 and all(r["agents"] == ["shelly", "inky"] for r in rules)
    assert {r["id"]: r["mode"] for r in rules if r["mode"] != "log"} == {"3-drive-delete-move": "block"}
    rules = [r for r in rules if r["mode"] == "log"]

    def hit(tool, text):
        return [r["id"][0] for r in rules if risky_hook.matches(r, tool, text)]

    assert hit("Bash", "echo hi | sendmail bob@example.com") == ["1"]
    assert hit("mcp__gmail__send_message", "mcp__gmail__send_message {}") == ["1"]
    assert hit("Bash", "curl -X POST https://api.stripe.com/v1/charges") == ["2"]
    assert hit("Bash", "rm -rf ~/Documents/taxes") == ["3"]
    assert "4" in hit("mcp__calendar__respond_to_event", 'mcp__calendar__respond_to_event {"r": "accept"}')
    assert hit("Bash", "gh repo edit x --visibility public") == ["5"]
    assert hit("Bash", "op item edit Bank password=x") == ["6"]
    assert hit("Bash", "sudo launchctl kickstart -k system/x") == ["7"]
    assert hit("Bash", "launchctl kickstart -k gui/501/com.mediaapp.server") == ["7"]
    assert hit("Bash", "crontab -e") == ["8"]
    # ordinary work does not match
    for cmd in (
        "ls ~/selfheal/logs",
        "uv run pytest -q",
        "git push origin task/1",
        "cat ~/Library/LaunchAgents/x",
    ):
        assert hit("Bash", cmd) == [], cmd


def test_osascript_rules_match_and_stay_fast_on_hostile_text():
    """Review fix 9: the osascript rules use bounded lookaheads, not [\\s\\S]*...[\\s\\S]* chains."""
    import time

    rules, _ = risky_hook.load_rules(str(RULES))

    def hit(text):
        return [r["id"][0] for r in rules if risky_hook.matches(r, "Bash", text)]

    assert "1" in hit('osascript -e \'tell application "Messages" to send "hi" to buddy "x"\'')
    assert "4" in hit("osascript -e 'tell application \"Calendar\" to delete event 3'")
    assert hit("osascript -e 'display notification \"done\"'") == []
    hostile = "osascript " * 400 + "Mail Calendar " * 100  # many starts, no verb at the end
    t0 = time.monotonic()
    for _ in range(5):
        hit(hostile[: risky_hook.MAX_TEXT])
    assert time.monotonic() - t0 < 2.0


def test_log_mode_records_and_lets_the_call_through(tmp_path):
    code, err, log, matches = _hook(tmp_path, bash("sudo ls /var/root"), task=7, kind="chat")
    assert code == 0, err
    rec = json.loads(matches.read_text().splitlines()[0])
    assert rec["rule"] == "7-admin-other-services" and rec["decision"] == "logged" and rec["task"] == 7
    assert rec["permission_mode"] == "bypassPermissions"
    assert json.loads(log.read_text().splitlines()[0])["event"] == "RiskyMatch"
    # rules apply only to the listed agents
    code, _, _, m2 = _hook(tmp_path / "x", bash("sudo ls"), agents="mini-worker")
    assert code == 0 and not m2.exists()


@pytest.mark.parametrize(
    "cmd, secret",
    [
        ("sudo security add-generic-password -U -a me -s svc -w hunter2pw", "hunter2pw"),
        ("sudo curl -u alice:hunter2pw https://x", "hunter2pw"),
        ("sudo dscl . -passwd /Users/bob oldpw111 newpw222", "pw222"),
        ("sudo tool --password=hunter2pw", "hunter2pw"),
        ("sudo somecli -p hunter2pw", "hunter2pw"),
    ],
)
def test_risky_match_excerpts_are_redacted(tmp_path, cmd, secret):
    """Review fix 1: the matches file (reported to the coordinator) and the audit log never carry
    the secret of a matched command."""
    code, err, log, matches = _hook(tmp_path, bash(cmd))
    assert code == 0, err
    assert matches.exists() and secret not in matches.read_text() and "[REDACTED]" in matches.read_text()
    assert secret not in log.read_text()


_G = "~/Library/CloudStorage/GoogleDrive-owner@example.com/My Drive"


def _drive_rule() -> dict:
    rules, _ = risky_hook.load_rules(str(RULES))
    return next(r for r in rules if r["id"] == "3-drive-delete-move")


@pytest.mark.parametrize(
    "cmd",
    [
        "harbor-drive rm 'My Drive/a.pdf'",
        "harbor-drive --account work mv 'My Drive/a' 'My Drive/b'",
        "harbor-drive -- rm X",  # reviewer bypasses (task 0063 review) from here on
        "harbor-drive r''m X",
        'harbor-drive "r"m X',
        "harbor-drive r\\m X",
        f'cd "{_G}" && rm x',
        f'D="{_G}"; rm "$D/x"',
        "rm -rf ~/Library/CloudStorage/*",
        f'find "{_G}" -name "*.tmp" -delete',
        f'rsync -a --delete /tmp/empty/ "{_G}/"',
        f': > "{_G}/f.txt"',
        f'cp /dev/null "{_G}/f.txt"',
        f"python3 -c \"import os; os.remove('{_G}/f')\"",
        "python3 -c 'from agent_harbor.connectors import drive_folder as d'",
        "python3 - <<'EOF'\nfrom agent_harbor.engine import tool_cli\nEOF",
        "python -I -m agent_harbor.engine.tool_cli drive rm 'My Drive/x'",
    ],
)
def test_drive_rule_blocks_known_bypasses(tmp_path, cmd):
    assert risky_hook.matches(_drive_rule(), "Bash", cmd), cmd
    code, err, _, _ = _hook(tmp_path, bash(cmd))  # the real template: this rule is in block mode
    assert code == 2 and "3-drive-delete-move" in err


@pytest.mark.parametrize(
    "cmd",
    [
        "harbor-drive ls 'My Drive/rm'",
        "harbor-drive write --replace 'My Drive/mv.txt'",
        "harbor-drive mkdir 'My Drive/Receipts'",
        "harbor-drive read 'My Drive/notes.txt'",
        "uv run pytest tests/test_drive_folder.py -q",
        f'ls "{_G}"',
        "rm -rf /tmp/scratch",
    ],
)
def test_drive_rule_lets_ordinary_work_through(tmp_path, cmd):
    assert not risky_hook.matches(_drive_rule(), "Bash", cmd), cmd
    code, _, _, _ = _hook(tmp_path, bash(cmd))
    assert code == 0


def test_drive_rule_blocks_file_tools_on_drive_paths(tmp_path):
    for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        ev = {**bash("x"), "tool_name": tool, "tool_input": {"file_path": f"/Users/s/{_G[2:]}/a.txt"}}
        code, err, _, _ = _hook(tmp_path, ev)
        assert code == 2 and "3-drive-delete-move" in err, tool
    ev = {**bash("x"), "tool_name": "Read", "tool_input": {"file_path": f"/Users/s/{_G[2:]}/a.txt"}}
    assert _hook(tmp_path, ev)[0] == 0  # reading is fine


def test_overlong_command_counts_as_a_block_match(tmp_path):
    cmd = "echo " + "a" * 4100  # nothing risky in it, but too long to check in full
    code, err, _, matches = _hook(tmp_path, bash(cmd))
    assert code == 2 and json.loads(matches.read_text().splitlines()[0])["rule"] == "3-drive-delete-move"
    assert _hook(tmp_path, bash("echo " + "a" * 100))[0] == 0


def test_drive_rule_patterns_stay_fast_on_hostile_text():
    rules, _ = risky_hook.load_rules(str(RULES))
    for text in ("harbor-drive " + "- " * 2000, "CloudStorage " + "a" * 4000, "tool_cli " + "-c" * 2000):
        t0 = time.monotonic()
        for r in rules:
            risky_hook.matches(r, "Bash", text)
        assert time.monotonic() - t0 < 0.5


def test_unreadable_rules_fail_open_and_write_one_incident_per_hour(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    for _ in range(2):
        code, err, _, _ = _hook(tmp_path, bash("sudo reboot"), rules=bad, incidents=spool)
        assert code == 0 and "not checked" in err
    files = sorted(spool.glob("*.json"))
    assert len(files) == 1  # once per hour
    from agent_harbor.incidents import parse_event

    ev = parse_event(files[0].read_bytes())
    assert ev.service == "harbor_risky_hook" and ev.severity == "warning"
    # no spool folder (the MacBook): nothing written, still fail open
    code, _, _, _ = _hook(tmp_path, bash("ls"), rules=bad, incidents=tmp_path / "none")
    assert code == 0 and not (tmp_path / "none").exists()


def _block_rules(tmp: Path) -> Path:
    d = json.loads(RULES.read_text())
    for r in d["rules"]:
        r["mode"] = "block"
    p = tmp / "block.json"
    p.write_text(json.dumps(d))
    return p


def test_block_mode_blocks_even_in_bypass_and_routes_to_ask(tmp_path):
    rules = _block_rules(tmp_path)
    code, err, _, matches = _hook(tmp_path, bash("sudo reboot"), rules=rules)
    assert code == 2 and "ask_owner" in err and '"approval"' in err
    assert json.loads(matches.read_text())["decision"] == "blocked"


def test_block_mode_honours_one_approval_grant_once(tmp_path):
    rules = _block_rules(tmp_path)
    grants = tmp_path / "grants.json"
    grants.write_text(json.dumps([risky_hook.action_hash("Bash", "sudo reboot")]))
    code, _, _, matches = _hook(tmp_path, bash("sudo reboot"), rules=rules, grants=grants)
    assert code == 0 and json.loads(matches.read_text())["decision"] == "allowed-by-approval"
    code, _, _, _ = _hook(tmp_path, bash("sudo reboot"), rules=rules, grants=grants)
    assert code == 2  # used once
    code, _, _, _ = _hook(tmp_path, bash("sudo reboot now"), rules=rules, grants=grants)
    assert code == 2  # a different action is not covered


def test_broken_rules_fail_open_and_ask_call_records_the_session(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    code, err, _, _ = _hook(tmp_path, bash("sudo reboot"), rules=bad)
    assert code == 0 and "not checked" in err
    ask_file = tmp_path / "ask-9.json"
    ev = {"session_id": "sess-xyz", "tool_name": "mcp__ask__ask_owner", "tool_input": {"question": "?"}}
    code, _, _, _ = _hook(tmp_path, ev, ask_file=ask_file)
    assert code == 0 and (tmp_path / "ask-9.json.session").read_text() == "sess-xyz"


# ---- worker: session flags and a full run --------------------------------------------------------------


def test_session_has_both_hooks_bypass_and_the_ask_tool(tmp_path):
    h = Harness(tmp_path)
    cfg = h.worker_cfg(agent_name="shelly")
    s = session.prepare(cfg, {"task_id": 3, "execution_id": 11, "kind": "chat"})
    assert s.argv[0] == session.SKIP_PERMISSIONS
    settings = json.loads(s.argv[s.argv.index("--settings") + 1])
    assert settings["disableAllHooks"] is False
    cmds = [g["hooks"][0]["command"] for g in settings["hooks"]["PreToolUse"]]
    assert any("audit_hook.py" in c for c in cmds) and any("risky_hook.py" in c for c in cmds)
    assert s.env["HARBOR_ASK_FILE"].endswith("ask-11.json")
    mcp = json.loads(s.argv[s.argv.index("--mcp-config") + 1])["mcpServers"]
    assert mcp["ask"]["command"] == sys.executable and mcp["ask"]["args"][1].endswith("tools/ask/server.py")
    dev = session.prepare(cfg, {"task_id": 4, "execution_id": 12, "kind": "dev"})
    assert "HARBOR_ASK_FILE" not in dev.env  # only chat tasks can be parked


FAKE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    # Fake claude for test_ask_tool: runs the PreToolUse hooks like Claude Code, then calls the real
    # ask MCP server from --mcp-config (FAKE_ASK=1), optionally keeps going (FAKE_HANG=1).
    import json, os, subprocess, sys, time
    argv = sys.argv[1:]
    if argv == ["--version"]:
        print("2.1.311 (Claude Code)"); sys.exit(0)
    if "-p" in argv:  # like real `claude -p` (and tests/fixtures/fake_claude): no argument = stdin
        i = argv.index("-p") + 1
        if i >= len(argv) or argv[i].startswith("--"):
            argv = argv[:i] + [sys.stdin.read()] + argv[i:]
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"argv": argv}) + "\\n")
    sid = argv[argv.index("--resume") + 1] if "--resume" in argv else "sess-new-1"
    if "--resume" in argv and sid == os.environ.get("FAKE_GONE"):
        print("No conversation found with session ID: " + sid, file=sys.stderr); sys.exit(1)
    settings = json.loads(argv[argv.index("--settings") + 1])
    def hooks(tool, tool_input):
        ev = {"session_id": sid, "tool_name": tool, "tool_input": tool_input,
              "permission_mode": "bypassPermissions", "hook_event_name": "PreToolUse"}
        for g in settings["hooks"]["PreToolUse"]:
            for hk in g["hooks"]:
                r = subprocess.run(hk["command"], shell=True, input=json.dumps(ev), text=True,
                                   capture_output=True)
                if r.returncode == 2:
                    return False
        return True
    if os.environ.get("FAKE_BASH"):
        hooks("Bash", {"command": os.environ["FAKE_BASH"]})
    result = "done"
    if os.environ.get("FAKE_ASK") == "1" and "Owner answered" not in argv[argv.index("-p") + 1]:
        args = {"question": "Monday or Tuesday?", "options": ["Monday", "Tuesday"]}
        hooks("mcp__ask__ask_owner", args)
        srv = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["ask"]
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "ask_owner", "arguments": args}}]
        p = subprocess.run([srv["command"], *srv["args"]], input="".join(json.dumps(m) + "\\n" for m in msgs),
                           capture_output=True, text=True)
        result = json.loads(p.stdout.splitlines()[-1])["result"]["content"][0]["text"]
        if os.environ.get("FAKE_HANG") == "1":
            time.sleep(60)
        result = "Waiting for Owner's answer."
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": result,
                      "session_id": sid, "num_turns": 1, "total_cost_usd": 0.0, "duration_ms": 5,
                      "usage": {"input_tokens": 1, "output_tokens": 1}}))
    """
)


def fake_worker(h: Harness, tmp: Path, monkeypatch) -> tuple[WorkerDaemon, Path]:
    fake = tmp / "fake_claude_ask"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    log = tmp / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    d = WorkerDaemon(h.worker_cfg(agent_name="shelly", claude_bin=str(fake)), h.client(MINI_TOKEN))
    d.register()
    return d, log


@pytest.mark.parametrize("hang", [False, True])
async def test_worker_run_asks_parks_and_resumes_in_the_same_session(tmp_path, monkeypatch, hang):
    h = Harness(tmp_path)
    topics = await h.start()
    monkeypatch.setenv("FAKE_ASK", "1")
    monkeypatch.setenv("FAKE_BASH", "sudo ls /var/root")
    if hang:  # the session keeps going after asking: the worker stops it after the grace period
        monkeypatch.setenv("FAKE_HANG", "1")
        monkeypatch.setattr(ask_park, "GRACE_S", 0.3)
    w, log = fake_worker(h, tmp_path, monkeypatch)
    await h.send("book the dentist", thread_id=topics["mac_mini"])
    w.run_once()
    t = h.db.one("SELECT * FROM task")
    assert t["status"] == "waiting_for_approval"
    a = the_ask(h)
    assert a["question"] == "Monday or Tuesday?" and a["session_id"] == "sess-new-1"
    assert a["caller"] == "shelly" and a["scope"] == "personal"
    assert not list((tmp_path / "worker-state" / "sessions").glob("ask-*"))  # run files cleaned up
    await h.gw.flush_outbox()
    texts = [m["text"] for m in h.bot.sent()]
    risky = [x for x in texts if "risky-actions check" in x]
    assert risky and "7-admin-other-services" in risky[0]  # log mode: reported
    assert "/var/root" not in risky[0]  # rule and tool only, never the command excerpt
    assert w.run_once() is None  # the worker is free
    # The owner answers: the next run resumes the same Claude session with the answer
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Monday")))
    monkeypatch.delenv("FAKE_HANG", raising=False)
    w.run_once()
    rec = [json.loads(x) for x in log.read_text().splitlines() if "-p" in x][-1]
    last = rec["argv"]
    assert last[last.index("--resume") + 1] == "sess-new-1"
    # the fake puts a stdin prompt (v2 chat turns, integration 0138) where -p's argument would be
    assert "His answer: Monday" in last[last.index("-p") + 1]
    assert h.db.task(t["task_id"])["status"] == "completed" and the_ask(h)["status"] == "resumed"


async def test_lost_session_retry_that_asks_parks_with_the_new_session(tmp_path, monkeypatch):
    """Review fixes 10 and 11: the stored session is gone, the fresh session asks and is stopped
    (PARKED): the task is parked (not failed), bound to the session the hook recorded."""
    h = Harness(tmp_path)
    topics = await h.start()
    monkeypatch.setenv("FAKE_ASK", "1")
    monkeypatch.setenv("FAKE_HANG", "1")
    monkeypatch.setenv("FAKE_GONE", "sess-gone")
    monkeypatch.setattr(ask_park, "GRACE_S", 0.3)
    w, log = fake_worker(h, tmp_path, monkeypatch)
    await h.send("book the dentist", thread_id=topics["mac_mini"])
    t = h.db.one("SELECT * FROM task")
    now = h.db.now()
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO session (session_id, conversation_id, agent_id, status, started_at, last_used_at)"
            " VALUES ('sess-gone', ?, 'mini-worker', 'active', ?, ?)",
            (t["conversation_id"], now, now),
        )
    w.run_once()
    argvs = [json.loads(x)["argv"] for x in log.read_text().splitlines()]
    assert argvs[0][argvs[0].index("--resume") + 1] == "sess-gone" and "--resume" not in argvs[1]
    assert h.db.task(t["task_id"])["status"] == "waiting_for_approval"
    assert the_ask(h)["session_id"] == "sess-new-1"
    e = h.db.executions_for_task(t["task_id"])[-1]
    assert e["status"] == "completed" and not e["error"], dict(e)  # parked, not "exited -3"


@pytest.mark.live
def test_live_hook_runs_under_bypass_permissions_on_real_claude():
    """Deploy check (needs the real, pinned claude): see the design notes step 3."""
    pytest.skip("run by hand at deploy time")
