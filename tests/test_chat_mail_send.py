"""Task 0065: Shelly sends email from a chat session with the owner's approval.

The chain under test: the ask MCP server takes the exact message (`mail`), the worker relays it,
the coordinator parks the task, renders the email for Telegram from the object it hashes (To, Cc,
Subject, full body), only the owner can approve, the `harbor_mac_approval` view (migration 0023)
returns the chat approval as 'ask-<id>', and the testing build of harbor-mac accepts exactly that
message once (`mail send --check-only`, then the ledger and send_used_at). Any change after the
approval is refused.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from phase1_helpers import AUTH, STRANGER, Clock, Harness
from test_ask_tool import _hook, _mcp, bash, btn, callback, parked_task, the_ask

from agent_harbor import ask, send_reconcile
from agent_harbor.engine import executor
from agent_harbor.gateway.tg_format import render_chunks
from agent_harbor.worker import ask_park, risky_hook, runner_claude, session

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tools" / "harbor-mac" / "build.sh"

MAIL = {
    "to": ["ana@example.com"],
    "cc": ["luis@example.com"],
    "subject": "Re: cena del sábado",
    "body": "Hola Ana,\n\nSí, nos vemos el sábado a las 8.\n\nSaludos,\nOwner",
}
CANON = {**MAIL, "bcc": [], "from": f"Sam Rivera <{ask.DEFAULT_FROM}>"}  # task 0072: display name


def ask_body(mail: dict | None = None) -> dict:
    """The `ask` field as the worker reports it (after ask_park.sanitize)."""
    raw = {
        "question": "Send this reply to Ana?",
        "kind": "approval",
        "why": "You asked me to confirm Saturday.",
        "mail": dict(mail or CANON),
        "caller": "shelly",
        "scope": "personal",
    }
    return ask_park.sanitize(raw)


def now_harness(tmp: Path) -> Harness:
    """Real wall clock: the helper checks expires_at against its own clock."""
    c = Clock()
    c.t = datetime.now(UTC)
    return Harness(tmp, clock=c, home=tmp / "agent-harbor")


def view(h: Harness, approval_id: str):
    con = sqlite3.connect(f"file:{h.cfg.db_path}?mode=ro", uri=True)
    try:
        return con.execute(
            "SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval"
            " WHERE approval_id = ?1",
            (approval_id,),
        ).fetchone()
    finally:
        con.close()


# ---- policy and the MCP server ----------------------------------------------------------------------


def test_check_mail_canonical_defaults_and_refusals():
    m, why = ask.check_mail(MAIL)
    assert why is None and m == CANON
    assert ask.mail_hash(m) == executor.mail_hash(m)  # one hash, same as the email path's
    m, _ = ask.check_mail({**MAIL, "from": "owner@work.example"})
    assert m["from"] == "Sam Rivera <owner@work.example>"
    for bad, word in [
        ({**MAIL, "to": []}, "at least one"),
        ({**MAIL, "to": ["not an address"]}, "not an email"),
        ({**MAIL, "from": "someone@evil.example"}, "Owner's accounts"),
        ({**MAIL, "subject": "a\nBcc: x@y.z"}, "one line"),
        ({**MAIL, "body": " "}, "empty"),
        ({**MAIL, "body": "x" * 3000}, "too long"),
        ({**MAIL, "reply_to": "x@y.z"}, "unknown fields"),
    ]:
        m, why = ask.check_mail(bad)
        assert m is None and word in why, (bad, why)


def test_from_gets_the_configured_display_name_task_0072(tmp_path, monkeypatch):
    monkeypatch.delenv("HARBOR_HOME", raising=False)
    # The model may write a name; only the address is its choice, the name comes from config.
    named = ("Someone Else <Owner@Example.com>", "Sam Rivera <owner@example.com>")
    for sender in ("owner@example.com", *named):
        m, why = ask.check_mail({**MAIL, "from": sender})
        assert why is None and m["from"] == "Sam Rivera <owner@example.com>", sender
        again, _ = ask.check_mail(m)  # canonical in, same canonical out (coordinator re-check)
        assert again == m
    for bad in ("Sam Rivera <someone@evil.example>", "Owner <owner@example.com> <x@evil.example>"):
        m, why = ask.check_mail({**MAIL, "from": bad})
        assert m is None and "Owner's accounts" in why, bad
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    allow = home / "config" / "mail-allowlist.json"
    monkeypatch.setenv("HARBOR_HOME", str(home))
    allow.write_text(json.dumps({"enabled": True, "owner_display_name": "Sam Rivéra"}))
    m, _ = ask.check_mail(MAIL)
    assert m["from"] == "Sam Rivéra <owner@example.com>"
    assert ask.render_mail(m).startswith("From: Sam Rivéra <owner@example.com>\n")
    assert ask.mail_hash(m) != ask.mail_hash({**m, "from": "owner@example.com"})  # name is hashed
    for bad_name in ("Evil, <x@evil.example>", "A <b>", "x" * 65, "", 7):
        allow.write_text(json.dumps({"owner_display_name": bad_name}))
        assert ask.owner_display_name() == "Sam Rivera", bad_name
    allow.write_text("not json")
    assert ask.owner_display_name() == "Sam Rivera"


def test_mcp_server_takes_the_exact_mail_and_refuses_mail_send_without_it(tmp_path):
    f = tmp_path / "ask-1.json"
    env = {**os.environ, "HARBOR_ASK_FILE": str(f)}
    out = _mcp(
        env,
        [
            {"question": "Send?", "kind": "approval", "action": {"tool": "mail.send", "text": "To: a@b.c"}},
            {"question": "Send?", "mail": {**MAIL, "from": "x@evil.example"}},
            {"question": "Send this reply to Ana?", "mail": MAIL},
        ],
    )
    tool = out[1]["result"]["tools"][0]
    assert "mail" in tool["inputSchema"]["properties"]
    assert "harbor-mail send --approval" in tool["description"]
    no_mail, bad_from, sent = (m["result"] for m in out[2:])
    assert no_mail["isError"] and "`mail` field" in no_mail["content"][0]["text"]
    assert bad_from["isError"] and "Owner's accounts" in bad_from["content"][0]["text"]
    assert not sent["isError"] and "parked" in sent["content"][0]["text"]
    body = json.loads(f.read_text())
    assert body["kind"] == "approval" and body["mail"] == CANON
    assert body["action"]["tool"] == "mail.send" and body["action"]["text"] == ask.render_mail(CANON)
    assert ask_park.sanitize(body)["mail"] == CANON  # the worker relays it unchanged


# ---- park, Telegram, approve, view --------------------------------------------------------------------


async def test_chat_email_is_shown_in_full_and_only_owner_can_approve(tmp_path):
    h = now_harness(tmp_path)
    tid, c, _ = await parked_task(h, ask_body())
    a = the_ask(h)
    assert h.db.task(tid)["status"] == "waiting_for_approval"
    assert a["send_hash"] == ask.mail_hash(CANON) and a["free_text"] == 0
    assert json.loads(a["action"])["mail"] == CANON  # bound by the question's payload hash too
    text = h.bot.sent()[-1]["text"]
    for part in ("To: ana@example.com", "Cc: luis@example.com", "Subject: Re: cena del sábado",
                 "From: Sam Rivera <owner@example.com>", MAIL["body"]):
        assert part in text, part
    aid = ask.send_approval_id(a["ask_id"])
    row = view(h, aid)
    assert row[0] == "mail.send" and row[1] == a["send_hash"] and row[2] == "pending" and row[4] is None
    assert row[3] > datetime.now(UTC).timestamp()  # epoch seconds, the question's expiry
    # a stranger cannot approve
    note, ok = h.service.asks.answer(STRANGER, STRANGER, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert not ok and view(h, aid)[2] == "pending"
    # The owner approves: approved and unused
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve"), user=AUTH))
    assert view(h, aid)[2] == "approved" and view(h, aid)[4] is None
    lease = c.post("/v1/lease/next").json()["task"]
    assert lease["task_id"] == tid and lease["session_id"] == "sess-1"
    assert f"harbor-mail send --approval {aid} --input -" in lease["prompt"]
    assert json.dumps(CANON, ensure_ascii=False, sort_keys=True) in lease["prompt"]
    # the resumed run reports: the approval is used (single use), whatever the run did
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    r = c.post(f"/v1/executions/{eid}/complete",
               json={"fencing_token": fence, "status": "completed", "result": "Sent."})
    assert r.status_code == 200, r.text
    assert the_ask(h)["status"] == "resumed" and view(h, aid)[4] is not None


async def test_rejected_or_plain_approvals_never_appear_as_sendable(tmp_path):
    h = now_harness(tmp_path)
    await parked_task(h, ask_body())
    a = the_ask(h)
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Reject")))
    assert view(h, ask.send_approval_id(a["ask_id"]))[2] == "rejected"
    # an ordinary (non-email) approval has no send_hash, so no helper row at all
    h2 = now_harness(tmp_path / "two")
    body = {"question": "Run it?", "kind": "approval", "action": {"tool": "Bash", "text": "ls"},
            "caller": "shelly", "scope": "personal"}
    await parked_task(h2, body)
    assert view(h2, ask.send_approval_id(the_ask(h2)["ask_id"])) is None


async def test_coordinator_refuses_a_bad_email_and_never_trusts_model_text(tmp_path):
    h = now_harness(tmp_path)
    body = ask_body({**CANON, "from": "boss@evil.example"})
    tid, _, _ = await parked_task(h, body)
    assert h.db.task(tid)["status"] == "completed"  # not parked
    assert any("refused" in m["text"] and "Owner's accounts" in m["text"] for m in h.bot.sent())
    # model action text is replaced by the coordinator's rendering of the hashed object
    h2 = now_harness(tmp_path / "two")
    body = ask_body()
    fake = "To: someone-else@example.com\n\nother text"
    body["action"] = {"tool": "mail.send", "text": fake, "summary": ""}
    await parked_task(h2, body)
    a = the_ask(h2)
    assert json.loads(a["action"])["text"] == ask.render_mail(CANON)
    assert "someone-else" not in h2.bot.sent()[-1]["text"]


# ---- the real helper (testing build) against the migrated database ----------------------------------


@pytest.fixture(scope="module")
def helper(tmp_path_factory) -> Path:
    if sys.platform != "darwin" or shutil.which("swiftc") is None:
        pytest.skip("needs macOS and swiftc")
    dest = tmp_path_factory.mktemp("harbor-mac") / "harbor-mac-testing"
    p = subprocess.run(["/bin/zsh", str(BUILD), "--testing", "--out", str(dest)],
                       capture_output=True, text=True, timeout=600)
    assert p.returncode == 0, p.stderr + p.stdout
    return dest


def helper_send(binary: Path, root: Path, approval: str, mail: dict, *extra: str):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root.parent), "HARBOR_MAC_ROOT": str(root),
           "HARBOR_MAC_STOP_BEFORE_FRAMEWORK": "1", "HARBOR_MAC_SKIP_DISCLAIM": "1"}
    p = subprocess.run([str(binary), "mail", "send", "--approval", approval, *extra, "--input", "-"],
                       input=json.dumps(mail, ensure_ascii=False), capture_output=True, text=True,
                       env=env, timeout=30)
    return p.returncode, json.loads(p.stdout.strip().splitlines()[-1])


async def test_helper_sends_only_the_approved_message_once(tmp_path, helper):
    h = now_harness(tmp_path)
    root = h.cfg.home  # = HARBOR_MAC_ROOT: data/agent.sqlite is the coordinator's database
    tid, c, _ = await parked_task(h, ask_body())
    a = the_ask(h)
    aid = ask.send_approval_id(a["ask_id"])
    # before the owner answers: refused
    assert helper_send(helper, root, aid, CANON, "--check-only")[1]["error"] == "approval_not_approved"
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    code, out = helper_send(helper, root, aid, CANON, "--check-only")
    assert code == 0 and out["valid"] is True, out
    # any change after the approval is refused: recipient, cc, subject, body, from
    for changed in (
        {**CANON, "to": ["other@example.com"]},
        {**CANON, "cc": []},
        {**CANON, "subject": "Re: otra cosa"},
        {**CANON, "body": CANON["body"] + "\nPD: y trae vino"},
        {**CANON, "from": "owner@work.example"},
    ):
        code, out = helper_send(helper, root, aid, changed, "--check-only")
        assert code == 4 and out["error"] == "approval_payload_mismatch", (changed, out)
    # the real send passes every approval check (the testing build stops at the Mail gate: exit 9,
    # just before the helper burns the id in its ledger with O_EXCL)
    code, out = helper_send(helper, root, aid, CANON)
    assert code == 9, out
    # reuse after a send: the ledger entry the helper writes refuses the same id again
    ledger = root / "run" / "harbor-mac" / "used-approvals"
    ledger.mkdir(parents=True, exist_ok=True)
    (ledger / aid).write_text("1 x\n")
    code, out = helper_send(helper, root, aid, CANON)
    assert code == 4 and out["error"] == "approval_used"
    # and once the resumed run reports, the view itself says used (even without the ledger)
    lease = c.post("/v1/lease/next").json()["task"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    done = {"fencing_token": fence, "status": "completed", "result": "ok"}
    assert c.post(f"/v1/executions/{eid}/complete", json=done).status_code == 200
    shutil.rmtree(root / "run" / "harbor-mac" / "used-approvals")
    code, out = helper_send(helper, root, aid, CANON, "--check-only")
    assert code == 4 and out["error"] == "approval_used", out


# ---- what Shelly's chat session is told ----------------------------------------------------------------


def test_chat_brief_lists_mail_cal_reminders_for_shelly_personal_only(tmp_path):
    h = Harness(tmp_path)
    cfg = h.worker_cfg(agent_name="shelly")
    s = session.prepare(cfg, {"task_id": 3, "execution_id": 11, "kind": "chat"})
    names = [n for n, _ in s.cli_tools]
    assert {"mail", "cal", "reminders"} <= set(names)
    brief = session.tools_brief(s)
    assert "YOU CAN SEND EMAIL" in brief and "harbor-mail send --approval ask-<n>" in brief
    assert "Create without asking Owner" in brief
    cmd = runner_claude._with_tools_brief(["claude", "--append-system-prompt", "base"], brief)
    assert cmd[2].startswith("base\n\n") and "harbor-cal" in cmd[2]
    assert "may read files but not change anything or run commands" not in runner_claude.system_brief(
        {"conversation_title": "t", "conversation_id": 1}, "Shelly"
    )
    # a project topic (scope project:x) and Inky get none of them
    p = session.prepare(cfg, {"task_id": 4, "execution_id": 12, "kind": "chat", "project": {"name": "x"}})
    assert not {"mail", "cal", "reminders"} & {n for n, _ in p.cli_tools}
    inky = session.prepare(h.worker_cfg(agent_name="inky"),
                           {"task_id": 5, "execution_id": 13, "kind": "chat"})
    assert not {"mail", "cal", "reminders"} & {n for n, _ in inky.cli_tools}


# ---- review fixes (task 0065 review) -------------------------------------------------------------------


@pytest.mark.parametrize("bad,word", [
    ({"to": ["\u0430na@example.com"]}, "not an email"),          # Cyrillic a
    ({"to": ["ana@ex\u00e4mple.com"]}, "not an email"),          # non-ASCII domain
    ({"cc": ["luis@example.com\u200b"]}, "not an email"),
    ({"subject": "Re: pago\u202eflow"}, "invisible or bidi"),
    ({"subject": "Re:\u200b pago"}, "invisible or bidi"),
    ({"body": "Hola\u2066 Ana\u2069"}, "invisible or bidi"),
    ({"body": "\ufeffHola"}, "invisible or bidi"),
    ({"subject": "Re:\tpago"}, "control characters"),
    ({"subject": "Re: pago\x1b[31m"}, "control characters"),
    ({"body": "Hola\n\n\n\n\nAdios"}, "blank lines"),
    ({"body": "Hola\r\n \r\n\r\n\r\n\r\nAdios"}, "blank lines"),
    ({"from": "owner@icloud.example"}, "Owner's accounts"),
])
def test_unicode_tricks_and_blank_runs_are_refused(bad, word):
    m, why = ask.check_mail({**MAIL, **bad})
    assert m is None and word in why, why


def test_ordinary_unicode_and_three_blank_lines_are_fine():
    m, why = ask.check_mail({**MAIL, "body": "Gracias, señor Muñoz 👍\n\n\n\nSaludos"})
    assert why is None and m is not None


async def test_card_is_escaped_plain_text_headers_first_links_in_full(tmp_path):
    h = now_harness(tmp_path)
    body = (
        "Hola Ana,\n```\n<b>no tags</b> & [haz clic](http://evil.example/x)\n```\n"
        "Detalles: https://docs.example.com/a_b_c?x=1&y=2\n**no bold**\n> no quote"
    )
    await parked_task(h, ask_body({**CANON, "body": body}))
    stored = h.db.one("SELECT text FROM outbound_message WHERE kind='ask'")[0]
    html = "".join(render_chunks(stored))
    # the whole email block is one <pre>, escaped, exactly the body (``` cannot close it)
    pre = html[html.index("<pre>") + 5: html.index("</pre>")]
    assert pre.startswith(
        "From: Sam Rivera &lt;owner@example.com&gt;\nTo: ana@example.com\nCc: luis@example.com\n"
    )
    assert "&lt;b&gt;no tags&lt;/b&gt; &amp; [haz clic](http://evil.example/x)" in pre
    assert "https://docs.example.com/a_b_c?x=1&amp;y=2" in pre and "**no bold**" in pre
    assert "<a " not in html and "<b>" not in html and "<blockquote>" not in html
    # headers come first, Shelly's own words after, labelled as hers and also in <pre>
    assert html.index("To: ana@example.com") < html.index("Shelly's note")
    assert html.count("<pre>") == 2 and "Send this reply to Ana?" in html.split("<pre>")[2]


async def test_send_approval_expires_45_minutes_after_the_answer(tmp_path, helper):
    c = Clock()
    c.t = datetime.now(UTC) - timedelta(minutes=50)  # he answered 50 minutes ago
    h = Harness(tmp_path, clock=c, home=tmp_path / "agent-harbor")
    await parked_task(h, ask_body())
    a = the_ask(h)
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    aid = ask.send_approval_id(a["ask_id"])
    answered = datetime.strptime(the_ask(h)["answered_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    assert view(h, aid)[3] == int(answered.timestamp()) + ask.SEND_APPROVAL_TTL_S
    code, out = helper_send(helper, h.cfg.home, aid, CANON, "--check-only")
    assert code == 4 and out["error"] == "approval_expired", out


@pytest.mark.parametrize("end", ["stop", "failed"])
async def test_task_ending_before_the_send_burns_the_approval(tmp_path, end):
    h = now_harness(tmp_path)
    tid, _, _ = await parked_task(h, ask_body())
    a = the_ask(h)
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    aid = ask.send_approval_id(a["ask_id"])
    assert view(h, aid)[2] == "approved" and view(h, aid)[4] is None
    if end == "stop":
        assert h.db.cancel_task(tid, actor=f"telegram:{AUTH}")[0]
    else:
        with h.db.tx() as cur:
            cur.execute("UPDATE task SET status='failed' WHERE task_id=?", (tid,))
    assert view(h, aid)[4] is not None  # used: the helper refuses it (approval_used)


# ---- reconciliation -------------------------------------------------------------------------------------


async def test_reconcile_flags_sends_without_a_real_approval_once(tmp_path):
    h = now_harness(tmp_path)
    await parked_task(h, ask_body())
    good = the_ask(h)
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    # a second chat approval "approved" by writing the row directly (no answer from the owner)
    with h.db.tx() as c:
        c.execute("UPDATE ask_request SET status='cancelled' WHERE ask_id=?", (good["ask_id"],))
        c.execute(
            "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, kind, question,"
            " payload_hash, send_hash, status, answer_choice, answered_by, created_at, expires_at)"
            " SELECT task_id, conversation_id, agent_id, caller, kind, question, payload_hash, send_hash,"
            " 'answered', 'approve', 'telegram:1000000001', created_at, expires_at FROM ask_request"
            " WHERE ask_id=?",
            (good["ask_id"],),
        )
    forged = h.db.one("SELECT MAX(ask_id) FROM ask_request")[0]
    ledger = send_reconcile.ledger_dir(h.cfg)
    ledger.mkdir(parents=True)
    sh = good["send_hash"]
    (ledger / ask.send_approval_id(good["ask_id"])).write_text(f"1 {sh}\n")  # real
    (ledger / ask.send_approval_id(forged)).write_text(f"1 {sh}\n")  # no audit row
    (ledger / "ask-999").write_text(f"1 {sh}\n")  # no such approval
    (ledger / ("0" * 32)).write_text(f"1 {sh}\n")  # no such engine approval
    bad = dict(send_reconcile.check(h.db, h.cfg))
    assert set(bad) == {ask.send_approval_id(forged), "ask-999", "0" * 32}
    assert "no Approve from Owner" in bad[ask.send_approval_id(forged)]
    # the real one with another message's hash is flagged too
    (ledger / ask.send_approval_id(good["ask_id"])).write_text("1 " + "f" * 64 + "\n")
    assert "hash differs" in dict(send_reconcile.check(h.db, h.cfg))[ask.send_approval_id(good["ask_id"])]
    inc = h.db.query("SELECT severity, service, title FROM incident")
    assert len(inc) == 1 and inc[0]["severity"] == "critical" and inc[0]["service"] == "harbor_mail_send"
    n = h.db.one("SELECT COUNT(*) FROM incident_event")[0]
    audits = h.db.one("SELECT COUNT(*) FROM audit_event WHERE operation='mail.send.reconcile'")[0]
    send_reconcile.check(h.db, h.cfg)  # again: nothing new
    assert h.db.one("SELECT COUNT(*) FROM incident_event")[0] == n == 4
    assert h.db.one("SELECT COUNT(*) FROM audit_event WHERE operation='mail.send.reconcile'")[0] == audits


def test_reconcile_runs_from_maintenance_at_most_every_15_minutes(tmp_path, monkeypatch):
    h = now_harness(tmp_path)
    calls = []
    monkeypatch.setattr(send_reconcile, "check", lambda db, cfg: calls.append(1) or [])
    h.service.maintenance()
    h.service.maintenance()
    assert len(calls) == 1
    h.clock.advance(send_reconcile.INTERVAL_S)
    h.service.maintenance()
    assert len(calls) == 2


# ---- block-mode rules for Shelly (9-11) -------------------------------------------------------------------


RULES_FILE = ROOT / "config" / "risky-actions.json"


def _hits(tool: str, text: str) -> list[str]:
    rules, warnings = risky_hook.load_rules(str(RULES_FILE))
    assert not warnings
    return [r["id"].split("-")[0] for r in rules if risky_hook.matches(r, tool, text)
            and r["mode"] == "block"]


@pytest.mark.parametrize("tool,text,rule", [
    ("Bash", "sqlite3 ~/agent-harbor/data/agent.sqlite \"UPDATE ask_request SET answer_choice='x'\"", "9"),
    ("Bash", "cd ~/agent-harbor && sqlite3 data/agent.sqlite 'insert into audit_event values(1)'", "9"),
    ("Bash", "python3 -c \"import sqlite3; sqlite3.connect('/Users/s/agent-harbor/data/agent.sqlite')"
             ".execute('delete from ask_request')\"", "9"),
    ("Bash", "sqlite3 /tmp/x.db \"ATTACH '/Users/s/agent-harbor/data/agent.sqlite' AS h\"", "9"),
    ("Bash", "cp /tmp/forged.sqlite ~/agent-harbor/data/agent.sqlite", "9"),
    ("Write", "/Users/miniowner/agent-harbor/data/agent.sqlite", "9"),
    ("Bash", "rm ~/agent-harbor/run/harbor-mac/used-approvals/ask-7", "10"),
    ("Bash", "cd ~/agent-harbor && rm -rf run/harbor-mac", "10"),
    ("Bash", "echo 9999999999 > ~/agent-harbor/run/setup/harbor-mac", "10"),
    ("Bash", "printf '{}' > ~/agent-harbor/config/harbor-mac-targets.json", "10"),
    ("Bash", "sed -i '' 's/false/true/' ~/agent-harbor/config/mail-allowlist.json", "10"),
    ("Edit", "/Users/miniowner/agent-harbor/config/engine-connectors.json", "10"),
    ("Write", "/Users/miniowner/agent-harbor/venv/lib/python3.12/site-packages/agent_harbor/catalog_data/"
              "config/risky-actions.json", "10"),
    ("Bash", "~/agent-harbor/libexec/harbor-mac mail send --approval ask-3 --input - < m.json", "11"),
    ("Bash", "$HOME/agent-harbor/libexec/harbor-mac cal delete --url harbor://action/x", "11"),
])
def test_block_rules_catch_writes_to_harbor_state(tool, text, rule):
    assert rule in _hits(tool, text), text


@pytest.mark.parametrize("cmd", [
    "sqlite3 -readonly ~/agent-harbor/data/agent.sqlite \"SELECT approval_id FROM harbor_mac_approval\"",
    "harbor-mail send --approval ask-3 --input - < /tmp/m.json",
    "harbor-cal create --title Dentist --start 2026-11-02T10:00 --end 2026-11-02T11:00 --url harbor://action/d1",
    "cat ~/agent-harbor/config/harbor-mac-targets.json",
    "ls ~/agent-harbor/run",
    "uv run pytest -q tests/test_chat_mail_send.py",
])
def test_block_rules_leave_ordinary_work_alone(cmd):
    assert _hits("Bash", cmd) == [], cmd


def test_block_rule_blocks_shelly_not_inky_even_in_bypass(tmp_path):
    cmd = "sqlite3 ~/agent-harbor/data/agent.sqlite \"UPDATE ask_request SET answer_choice='approve'\""
    code, err, _, _ = _hook(tmp_path, bash(cmd))
    assert code == 2 and "9-harbor-state-db" in err
    code, _, _, _ = _hook(tmp_path / "i", bash(cmd), agents="inky")
    assert code == 0


def test_helper_refuses_non_ascii_addresses(helper, tmp_path):
    root = tmp_path / "agent-harbor"
    (root / "data").mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "HARBOR_MAC_ROOT": str(root),
           "HARBOR_MAC_STOP_BEFORE_FRAMEWORK": "1", "HARBOR_MAC_SKIP_DISCLAIM": "1"}
    for addr, code in (("ana@example.com", 0), ("\u0430na@example.com", 2), ("ana@ex\u00e4mple.com", 2)):
        p = subprocess.run([str(helper), "mail", "hash", "--input", "-"],
                           input=json.dumps({**CANON, "to": [addr]}), capture_output=True, text=True,
                           env=env, timeout=30)
        assert p.returncode == code, (addr, p.stdout)


# ---- task 0071: Contacts block rules (12, 13) and config/projects in rule 10 -------------------------


@pytest.mark.parametrize("tool,text,rule", [
    ("Bash", "osascript -e 'tell application \"Contacts\" to make new person "
             "with properties {first name:\"X\"}'", "12"),
    ("Bash", "osascript -l JavaScript -e 'var c = Application(\"Contacts\"); c.people[0].delete()'", "12"),
    ("Bash", "osascript <<'EOS'\ntell application \"Address Book\"\nsave\nend tell\nEOS", "12"),
    ("Bash", "osascript /tmp/x.scpt Contacts", "12"),
    ("Bash", "swift -e 'import Contacts; let r = CNSaveRequest()'", "12"),
    ("Bash", "rm ~/Library/Application\\ Support/AddressBook/AddressBook-v22.abcddb", "13"),
    ("Bash", "cd \"$HOME/Library/Application Support/AddressBook\" && mv Sources /tmp/x", "13"),
    ("Bash", "echo x > \"/Users/s/Library/Application Support/AddressBook/AddressBook-v22.abcddb\"", "13"),
    ("Bash", "sqlite3 ~/Library/Application\\ Support/AddressBook/AddressBook-v22.abcddb "
             "\"UPDATE ZABCDRECORD SET ZFIRSTNAME='x'\"", "13"),
    ("Bash", "python3 -c \"import sqlite3; c=sqlite3.connect('/Users/s/Library/Application Support/"
             "AddressBook/AddressBook-v22.abcddb'); c.execute('delete from ZABCDRECORD')\"", "13"),
    ("Bash", "python3 -c \"open('/Users/s/Library/Application Support/AddressBook/x', 'wb')"
             ".write(b'')\"", "13"),
    ("Bash", "python3 - <<'P'\nimport pathlib\n"
             "pathlib.Path('/Users/s/Library/Application Support/AddressBook/a').write_text('')\nP", "13"),
    ("Write", "/Users/miniowner/Library/Application Support/AddressBook/AddressBook-v22.abcddb", "13"),
    ("Edit", "/Users/miniowner/Library/Application Support/AddressBook/Sources/U/"
             "AddressBook-v22.abcddb", "13"),
    ("MultiEdit", "/Users/miniowner/Library/Application Support/AddressBook/Metadata/x.abcdp", "13"),
    ("Bash", "cat /tmp/t > ~/agent-harbor/config/projects/groceries.token", "10"),
    ("Bash", "cd ~/agent-harbor && rm config/projects/groceries.token", "10"),
    ("Write", "/Users/miniowner/agent-harbor/config/projects/groceries.token", "10"),
])
def test_block_rules_catch_contacts_scripting_and_store_writes(tool, text, rule):
    assert rule in _hits(tool, text), text


@pytest.mark.parametrize("cmd", [
    "harbor-contacts search Ana",
    "harbor-contacts-edit update --id X --approval ask-4 --input - < /tmp/c.json",
    "sqlite3 -readonly ~/Library/Application\\ Support/AddressBook/AddressBook-v22.abcddb "
    "\"SELECT count(*) FROM ZABCDRECORD\" 2>/dev/null",
    "ls -l ~/Library/Application\\ Support/AddressBook/",
    "osascript -e 'tell application \"Calendar\" to get name of calendars'",
    "ls ~/agent-harbor/config",
    "harbor-say --project groceries --text hi",
])
def test_contacts_block_rules_leave_reads_alone(cmd):
    assert _hits("Bash", cmd) == [], cmd


def test_contacts_block_rules_are_shelly_only(tmp_path):
    cmd = "osascript -e 'tell application \"Contacts\" to delete person 1'"
    code, err, _, _ = _hook(tmp_path, bash(cmd))
    assert code == 2 and "12-contacts-script" in err
    code, _, _, _ = _hook(tmp_path / "i", bash(cmd), agents="inky")
    assert code == 0
