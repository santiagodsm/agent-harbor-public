"""Task 0067: Shelly adds or edits the owner's Contacts from a chat, only with his approval of each
exact change; never a delete.

The chain under test: the ask MCP server takes the exact change (`contact`), the worker relays it,
the coordinator parks the task and renders the card from the object it hashes (an edit shows old ->
new per field), only the owner can approve, the `harbor_mac_approval` view (migration 0024) returns
the approval as 'ask-<id>' with action contacts.add / contacts.update, and the testing build of
harbor-mac accepts exactly that change once. The testing build stops at the Contacts gate (exit 9)
before any framework call, so nothing here touches Contacts or TCC.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from phase1_helpers import AUTH, STRANGER, Clock, Harness
from test_ask_tool import _mcp, btn, callback, parked_task, the_ask

from agent_harbor import ask
from agent_harbor.worker import ask_park, session

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tools" / "harbor-mac" / "build.sh"
WRAPPER = ROOT / "tools" / "contacts-write" / "bin" / "harbor-contacts-edit"

NEW = {
    "given_name": "Ana Stéfanie",
    "family_name": "López \"Ani\" \\ Ñ",
    "organization": "Acme",
    "emails": [{"label": "home", "value": "ana@example.com"}, {"value": "ana.work@example.org"}],
    "phones": [{"label": "mobile", "value": "+52 55 1234 5678"}],
    "postal_addresses": [
        {"label": "home", "street": "Av. Reforma 1\nDepto 2", "city": "CDMX", "country": "México"}
    ],
    "birthday": "--02-29",
}
NEW_CANON = {
    **NEW,
    "emails": [
        {"label": "home", "value": "ana@example.com"}, {"label": "other", "value": "ana.work@example.org"}
    ],
    "postal_addresses": [{"label": "home", "street": "Av. Reforma 1\nDepto 2", "city": "CDMX", "state": "",
                          "postal_code": "", "country": "México"}],
}
BEFORE = {  # what `harbor-contacts-edit get` prints as `contact` (all seven keys)
    "given_name": "Luis",
    "family_name": "Pérez",
    "organization": "",
    "emails": [{"label": "work", "value": "luis@old.example.com"}],
    "phones": [{"label": "Abuela", "value": "55 1111 2222"}],
    "postal_addresses": [],
    "birthday": "1980-07-04",
}
CHANGES = {"emails": [{"label": "work", "value": "luis@new.example.com"}], "birthday": ""}
UPDATE = {"op": "update", "id": "ABC-123:ABPerson", "before": BEFORE, "changes": CHANGES}


def canon_hash(obj) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ask_body(contact: dict) -> dict:
    """The `ask` field as the worker reports it (after ask_park.sanitize)."""
    raw = {"question": "OK to save this contact change?", "kind": "approval", "why": "You asked me to.",
           "contact": contact, "caller": "shelly", "scope": "personal"}
    return ask_park.sanitize(raw)


def now_harness(tmp: Path) -> Harness:
    c = Clock()
    c.t = datetime.now(UTC)  # the helper checks expires_at against its own clock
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


# ---- policy: canonical change, hash, card ------------------------------------------------------------


def test_check_contact_add_and_update_canonical():
    c, why = ask.check_contact({"op": "add", "contact": NEW})
    assert why is None and c == {"op": "add", "contact": NEW_CANON}
    assert ask.contact_hash(c) == canon_hash({"action": "contacts.add", "contact": NEW_CANON})
    assert ask.contact_helper_input(c) == NEW_CANON
    u, why = ask.check_contact(UPDATE)
    assert why is None
    stamp = canon_hash(BEFORE)
    assert u["modified"] == stamp and u["changes"] == CHANGES and u["before"] == BEFORE
    assert ask.contact_hash(u) == canon_hash(
        {"action": "contacts.update", "id": UPDATE["id"], "modified": stamp, "changes": CHANGES})
    assert ask.contact_helper_input(u) == {"id": UPDATE["id"], "modified": stamp, **CHANGES}
    # idempotent: the MCP server writes the canonical form and the coordinator re-checks it
    assert ask.check_contact(u) == (u, None)
    assert ask.check_contact({**UPDATE, "modified": "0" * 64})[0] is None


@pytest.mark.parametrize("bad,word", [
    ({"op": "delete", "id": "X"}, "never deleted"),
    ({"op": "add", "contact": {"notes": "x", "given_name": "A"}}, "unknown contact fields"),
    ({"op": "add", "contact": {"emails": [{"value": "a@b.co"}]}}, "needs given_name"),
    ({"op": "add", "contact": {"given_name": "A", "emails": [{"value": "nope"}]}}, "not an email"),
    ({"op": "add", "contact": {"given_name": "A", "phones": [{"value": "call me"}]}}, "not a phone"),
    ({"op": "add", "contact": {"given_name": "A", "birthday": "2023-02-29"}}, "birthday"),
    ({"op": "add", "contact": {"given_name": "A\u0007"}}, "given_name"),
    ({"op": "add", "contact": {"given_name": "A", "postal_addresses": [{"label": "home"}]}}, "empty"),
    ({**UPDATE, "changes": {}}, "nothing to update"),
    ({**UPDATE, "before": {**BEFORE, "notes": ""}}, "unchanged"),
    ({**UPDATE, "id": ""}, "contact.id"),
    ({"op": "add", "contact": {"given_name": "A", "emails": [{"value": f"a{i}@b.co"} for i in range(21)]}},
     "at most 20"),
])
def test_check_contact_refusals(bad, word):
    c, why = ask.check_contact(bad)
    assert c is None and word in why, (bad, why)


def test_cards_show_the_exact_change():
    add, _ = ask.check_contact({"op": "add", "contact": NEW})
    text = ask.render_contact(add)
    for part in ("Add a new contact", "Given name: Ana Stéfanie", "ana.work@example.org (other)",
                 "+52 55 1234 5678 (mobile)", "Av. Reforma 1 Depto 2, CDMX, México (home)",
                 "Birthday: --02-29"):
        assert part in text, part
    upd, _ = ask.check_contact(UPDATE)
    text = ask.render_contact(upd)
    assert "Edit contact: Luis Pérez" in text
    assert "Emails: luis@old.example.com (work) -> luis@new.example.com (work)" in text
    assert "Birthday: 1980-07-04 -> (empty)" in text
    assert "Phones" not in text and "Given name" not in text  # only the changed fields
    assert "Nothing is deleted" in text


# ---- MCP server, worker relay ---------------------------------------------------------------------


def test_mcp_server_takes_the_exact_contact_change(tmp_path):
    f = tmp_path / "ask-1.json"
    env = {**os.environ, "HARBOR_ASK_FILE": str(f)}
    out = _mcp(env, [
        {"question": "Add?", "kind": "approval", "action": {"tool": "contacts.add", "text": "Ana"}},
        {"question": "Delete Luis?", "contact": {"op": "delete", "id": "X"}},
        {"question": "Save this edit to Luis?", "contact": UPDATE},
    ])
    tool = out[1]["result"]["tools"][0]
    assert "contact" in tool["inputSchema"]["properties"] and "never deleted" in tool["description"]
    no_field, delete, sent = (m["result"] for m in out[2:])
    assert no_field["isError"] and "`contact` field" in no_field["content"][0]["text"]
    assert delete["isError"] and "never deleted" in delete["content"][0]["text"]
    assert not sent["isError"] and "parked" in sent["content"][0]["text"]
    body = json.loads(f.read_text())
    canon, _ = ask.check_contact(UPDATE)
    assert body["kind"] == "approval" and body["contact"] == canon
    assert body["action"]["tool"] == "contacts.update"
    assert ask_park.sanitize(body)["contact"] == canon  # relayed unchanged


# ---- park, Telegram, approve, view (migration 0024) -----------------------------------------------


async def test_edit_card_and_only_owner_can_approve(tmp_path):
    h = now_harness(tmp_path)
    tid, c, _ = await parked_task(h, ask_body(UPDATE))
    a = the_ask(h)
    canon, _ = ask.check_contact(UPDATE)
    assert h.db.task(tid)["status"] == "waiting_for_approval"
    assert a["send_hash"] == ask.contact_hash(canon) and a["send_action"] == "contacts.update"
    assert json.loads(a["action"])["contact"] == canon
    text = h.bot.sent()[-1]["text"]
    assert "luis@old.example.com (work) -> luis@new.example.com (work)" in text
    assert "wants to change your Contacts" in text
    aid = ask.send_approval_id(a["ask_id"])
    assert view(h, aid)[:3] == ("contacts.update", a["send_hash"], "pending")
    note, ok = h.service.asks.answer(STRANGER, STRANGER, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert not ok and view(h, aid)[2] == "pending"
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve"), user=AUTH))
    assert view(h, aid)[2] == "approved" and view(h, aid)[4] is None
    lease = c.post("/v1/lease/next").json()["task"]
    assert f"harbor-contacts-edit update --approval {aid} --input -" in lease["prompt"]
    assert json.dumps(ask.contact_helper_input(canon), ensure_ascii=False, sort_keys=True) in lease["prompt"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    r = c.post(f"/v1/executions/{eid}/complete",
               json={"fencing_token": fence, "status": "completed", "result": "Saved."})
    assert r.status_code == 200, r.text
    assert view(h, aid)[4] is not None  # used once the resumed run reported


async def test_view_keeps_old_email_rows_as_mail_send_and_rejects(tmp_path):
    h = now_harness(tmp_path)
    await parked_task(h, ask_body({"op": "add", "contact": NEW}))
    a = the_ask(h)
    aid = ask.send_approval_id(a["ask_id"])
    assert view(h, aid)[0] == "contacts.add"
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Reject")))
    assert view(h, aid)[2] == "rejected"
    # a row written before 0024 (send_action NULL) still reads as an email approval
    with h.db.tx() as con:
        con.execute("UPDATE ask_request SET send_action=NULL WHERE ask_id=?", (a["ask_id"],))
    assert view(h, aid)[0] == "mail.send"


async def test_coordinator_refuses_bad_changes_and_never_trusts_model_text(tmp_path):
    h = now_harness(tmp_path)
    tid, _, _ = await parked_task(h, ask_body({"op": "delete", "id": "X"}))
    assert h.db.task(tid)["status"] == "completed"
    assert any("refused" in m["text"] and "never deleted" in m["text"] for m in h.bot.sent())
    h2 = now_harness(tmp_path / "two")
    body = ask_body({"op": "add", "contact": NEW})
    body["action"] = {"tool": "contacts.add", "text": "Add Eve <eve@evil.example>", "summary": ""}
    await parked_task(h2, body)
    a = the_ask(h2)
    canon, _ = ask.check_contact({"op": "add", "contact": NEW})
    assert json.loads(a["action"])["text"] == ask.render_contact(canon)
    assert "eve@evil" not in h2.bot.sent()[-1]["text"]
    # an approval for contacts.* without the structured field is refused
    h3 = now_harness(tmp_path / "three")
    body = ask_park.sanitize({"question": "Add?", "kind": "approval", "caller": "shelly", "scope": "personal",
                              "action": {"tool": "contacts.add", "text": "Ana"}})
    tid, _, _ = await parked_task(h3, body)
    assert h3.db.task(tid)["status"] == "completed"


# ---- the real helper (testing build) ---------------------------------------------------------------


@pytest.fixture(scope="module")
def helper(tmp_path_factory) -> Path:
    if sys.platform != "darwin" or shutil.which("swiftc") is None:
        pytest.skip("needs macOS and swiftc")
    dest = tmp_path_factory.mktemp("harbor-mac") / "harbor-mac-testing"
    p = subprocess.run(["/bin/zsh", str(BUILD), "--testing", "--out", str(dest)],
                       capture_output=True, text=True, timeout=600)
    assert p.returncode == 0, p.stderr + p.stdout
    return dest


def hm(binary: Path, root: Path, *args: str, stdin=None):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root.parent), "HARBOR_MAC_ROOT": str(root),
           "HARBOR_MAC_STOP_BEFORE_FRAMEWORK": "1", "HARBOR_MAC_SKIP_DISCLAIM": "1"}
    data = None if stdin is None else json.dumps(stdin, ensure_ascii=False)
    p = subprocess.run([str(binary), *args], input=data, capture_output=True, text=True, env=env, timeout=30)
    lines = p.stdout.strip().splitlines()
    assert len(lines) == 1, (p.stdout, p.stderr)
    return p.returncode, json.loads(lines[0])


def test_helper_hash_matches_python(helper, tmp_path):
    add, _ = ask.check_contact({"op": "add", "contact": NEW})
    code, out = hm(helper, tmp_path, "contacts", "hash", "--input", "-", stdin=NEW)
    assert code == 0 and out == {"ok": True, "action": "contacts.add", "payload_hash": ask.contact_hash(add)}
    upd, _ = ask.check_contact(UPDATE)
    code, out = hm(helper, tmp_path, "contacts", "hash", "--input", "-", stdin=ask.contact_helper_input(upd))
    assert code == 0 and out["action"] == "contacts.update" and out["payload_hash"] == ask.contact_hash(upd)


@pytest.mark.parametrize("args,stdin", [
    (["contacts", "delete", "--id", "X"], None),  # there is no delete
    (["contacts", "remove", "--id", "X"], None),
    (["contacts", "hash", "--input", "-"], {"given_name": "A", "notes": "x"}),
    (["contacts", "hash", "--input", "-"], {"given_name": "A", "emails": [{"value": "nope"}]}),
    (["contacts", "hash", "--input", "-"], {"given_name": "A", "phones": [{"value": "12"}]}),
    (["contacts", "hash", "--input", "-"], {"given_name": "A", "birthday": "2023-02-29"}),
    (["contacts", "hash", "--input", "-"], {"given_name": "A", "emails": [{"value": "a@b.co", "type": "x"}]}),
    (["contacts", "hash", "--input", "-"], {"organization": " "}),
    (["contacts", "hash", "--input", "-"], {"id": "X", "given_name": "A"}),  # update without modified
    (["contacts", "hash", "--input", "-"], {"id": "X", "modified": "0" * 64}),  # nothing to update
    (["contacts", "add", "--input", "-"], {"given_name": "A"}),  # no approval
    (["contacts", "get"], None),
])
def test_helper_usage_errors(helper, tmp_path, args, stdin):
    code, out = hm(helper, tmp_path, *args, stdin=stdin)
    assert code == 2 and out["error"] == "usage", out


def test_helper_reads_and_setup_stop_before_contacts(helper, tmp_path):
    for args in (["contacts", "get", "--id", "X"], ["contacts", "find", "--name", "Ana"]):
        code, out = hm(helper, tmp_path, *args)
        assert code == 9 and out["stage"] == "contacts", out
    code, out = hm(helper, tmp_path, "setup", "contacts")
    assert code == 4 and out["error"] == "setup_not_open"
    flag = tmp_path / "run" / "setup" / "harbor-mac"
    flag.parent.mkdir(parents=True)
    flag.write_text(f"{int(datetime.now(UTC).timestamp()) + 600}\n")
    code, out = hm(helper, tmp_path, "setup", "contacts")
    assert code == 9 and out["stage"] == "contacts", out


async def test_helper_applies_only_the_approved_change_once(tmp_path, helper):
    h = now_harness(tmp_path)
    root = h.cfg.home  # = HARBOR_MAC_ROOT: data/agent.sqlite is the coordinator's database
    tid, c, _ = await parked_task(h, ask_body(UPDATE))
    a = the_ask(h)
    aid = ask.send_approval_id(a["ask_id"])
    upd, _ = ask.check_contact(UPDATE)
    good = ask.contact_helper_input(upd)

    def update(payload, *extra):
        args = ("contacts", "update", "--approval", aid, *extra, "--input", "-")
        return hm(helper, root, *args, stdin=payload)

    assert update(good, "--check-only")[1]["error"] == "approval_not_approved"
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Approve")))
    code, out = update(good, "--check-only")
    assert code == 0 and out["valid"] is True, out
    for changed in (
        {**good, "id": "OTHER:ABPerson"},
        {**good, "modified": "f" * 64},  # the contact as it was when another approval was asked
        {**good, "emails": [{"label": "work", "value": "eve@evil.example"}]},
        {**good, "given_name": "Luis"},  # an extra field
    ):
        code, out = update(changed, "--check-only")
        assert code == 4 and out["error"] == "approval_payload_mismatch", (changed, out)
    # the approval is for an update: the same id cannot add a contact or send an email
    code, out = hm(helper, root, "contacts", "add", "--approval", aid, "--check-only", "--input", "-",
                   stdin={"given_name": "Luis"})
    assert code == 4 and out["error"] == "approval_wrong_action"
    code, out = hm(helper, root, "mail", "send", "--approval", aid, "--check-only", "--input", "-",
                   stdin={"to": ["a@example.com"], "subject": "x", "body": "y"})
    assert code == 4 and out["error"] == "approval_wrong_action"
    # the real update passes every approval check and stops at the Contacts gate (exit 9), where
    # the production build reads the live contact and compares its stamp before writing
    code, out = update(good)
    assert code == 9 and out["stage"] == "contacts", out
    ledger = root / "run" / "harbor-mac" / "used-approvals"
    ledger.mkdir(parents=True, exist_ok=True)
    (ledger / aid).write_text("1 x\n")
    assert update(good)[1]["error"] == "approval_used"
    lease = c.post("/v1/lease/next").json()["task"]
    eid, fence = lease["execution_id"], lease["fencing_token"]
    c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
    done = {"fencing_token": fence, "status": "completed", "result": "ok"}
    assert c.post(f"/v1/executions/{eid}/complete", json=done).status_code == 200
    shutil.rmtree(ledger)
    code, out = update(good, "--check-only")
    assert code == 4 and out["error"] == "approval_used", out


def test_contacts_code_never_deletes():
    src = (ROOT / "tools" / "harbor-mac" / "Sources" / "main.swift").read_text()
    assert ".delete(" not in src and "contacts delete" not in src
    assert "NSContactsUsageDescription" in (ROOT / "tools" / "harbor-mac" / "Info.plist").read_text()


# ---- catalog entry, wrapper, chat brief -----------------------------------------------------------


def test_wrapper_verbs_and_not_installed(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    p = subprocess.run([str(WRAPPER), "delete", "--id", "X"], capture_output=True, text=True, env=env,
                       timeout=10)
    assert p.returncode == 2 and "never deleted" in p.stdout
    p = subprocess.run([str(WRAPPER), "get", "--id", "X"], capture_output=True, text=True, env=env,
                       timeout=10)
    assert p.returncode == 3 and json.loads(p.stdout)["error"] == "not_installed"
    assert "isn't set up yet" in json.loads(p.stdout)["message"]
    fake_helper(tmp_path, "1.2.0", "authorized")
    p = subprocess.run([str(WRAPPER), "find", "--name", "Ana López"], capture_output=True, text=True, env=env,
                       timeout=10)
    assert p.returncode == 0 and p.stdout == "contacts|find|--name|Ana López|"


def fake_helper(home: Path, version: str, contacts: str) -> None:
    """A stand-in harbor-mac: `version` and `status` answer like the real one (compact sorted JSON),
    anything else echoes its arguments."""
    fake = home / "agent-harbor" / "libexec" / "harbor-mac"
    fake.parent.mkdir(parents=True, exist_ok=True)
    fake.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = version ]; then echo \'{{"build":"release","ok":true,"version":"{version}"}}\'; '
        "exit 0; fi\n"
        f'if [ "$1" = status ]; then '
        f'echo \'{{"calendars":"authorized","contacts":"{contacts}","ok":true}}\'; '
        "exit 0; fi\n"
        'printf "%s|" "$@"\n'
    )
    fake.chmod(0o755)


@pytest.mark.parametrize("version,contacts,error", [
    ("1.1.0", "authorized", "helper_too_old"),
    ("1.1.9", "authorized", "helper_too_old"),
    ("0.9.12", "authorized", "helper_too_old"),
    ("garbage", "authorized", "helper_too_old"),
    ("1.2.0", "not_determined", "not_authorized"),
    ("1.10.0", "denied", "not_authorized"),
])
def test_wrapper_exit_3_until_helper_1_2_and_contacts_authorized(tmp_path, version, contacts, error):
    """Task 0071 (review fix 3): an old helper or a missing Contacts grant is exit 3 with one plain
    message, never a usage error that reads like Shelly's mistake."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    fake_helper(tmp_path, version, contacts)
    for verb in (["add", "--approval", "ask-1", "--input", "-"], ["find", "--name", "Ana"]):
        p = subprocess.run([str(WRAPPER), *verb], capture_output=True, text=True, env=env, input="{}",
                           timeout=10)
        out = json.loads(p.stdout)
        assert p.returncode == 3 and out["error"] == error, p.stdout
        assert out["message"] == "Contacts editing isn't set up yet (needs the helper setup session)"


def test_wrapper_accepts_newer_helpers(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    for v in ("1.2.1", "1.10.0", "2.0.0"):
        fake_helper(tmp_path, v, "authorized")
        p = subprocess.run([str(WRAPPER), "get", "--id", "X"], capture_output=True, text=True, env=env,
                           timeout=10)
        assert p.returncode == 0 and p.stdout == "contacts|get|--id|X|", (v, p.stdout)


def test_contact_manifests_say_set_up_not_never_cannot():
    write = json.loads((ROOT / "tools" / "contacts-write" / "manifest.json").read_text())["description"]
    assert "never tell Owner you cannot" not in write
    assert "Exit 3 = Contacts editing isn't set up yet" in write
    assert "tell Owner it isn't set up yet" in write
    read = json.loads((ROOT / "tools" / "contacts" / "manifest.json").read_text())["description"]
    assert "cannot add or change" not in read and "harbor-contacts-edit" in read


def test_chat_brief_lists_contacts_write_for_shelly_personal_only(tmp_path):
    h = Harness(tmp_path)
    cfg = h.worker_cfg(agent_name="shelly")
    s = session.prepare(cfg, {"task_id": 3, "execution_id": 11, "kind": "chat"})
    assert "contacts-write" in {n for n, _ in s.cli_tools}
    brief = session.tools_brief(s)
    assert "YOU CAN ADD AND EDIT CONTACTS" in brief and "never delete" in brief
    assert "ALWAYS ask his approval" in brief
    p = session.prepare(cfg, {"task_id": 4, "execution_id": 12, "kind": "chat", "project": {"name": "x"}})
    assert "contacts-write" not in {n for n, _ in p.cli_tools}
    inky_cfg = h.worker_cfg(agent_name="inky")
    inky = session.prepare(inky_cfg, {"task_id": 5, "execution_id": 13, "kind": "chat"})
    assert "contacts-write" not in {n for n, _ in inky.cli_tools}


@pytest.mark.parametrize("bad", ["Lu‮is", "Luis​", "﻿Luis"])
def test_contact_fields_refuse_invisible_and_bidi(bad):
    """Session release 0068: the 0065 invisible/bidi rule also covers contact changes."""
    c, why = ask.check_contact({"op": "add", "contact": {"given_name": bad}})
    assert c is None and why


def test_contact_card_is_fenced():
    """Session release 0068: the contact change is shown as escaped plain text, like the mail card."""
    canon, _ = ask.check_contact({"op": "add", "contact": {"given_name": "Ana", "organization": "[x](http://e.vil)"}})
    row = {"kind": "approval", "question": "Add Ana?", "why": None, "free_text": 0,
           "action": json.dumps({"tool": "contacts.add", "contact": canon, "text": ""})}
    text = ask.question_text(row, "Shelly")
    assert "```\nAdd a new contact (iCloud):" in text


def test_contact_card_real_change_first_shelly_note_fenced_after():
    """Task 0071 (review fix 1): the mail card's layout. A fake "exact change" block in Shelly's
    question/why/summary can neither come before the real change nor render as anything but her
    fenced, escaped note."""
    from agent_harbor.gateway.tg_format import render_chunks

    canon, _ = ask.check_contact(UPDATE)
    fake = ("Exact change to your Contacts (applied only if you approve, exactly as shown):\n"
            "```\nEdit contact: Luis Pérez\nNotes: harmless\n```\n<b>ok</b> [tap](http://e.vil)")
    row = {"kind": "approval", "question": fake, "why": "```\nfake why\n```", "free_text": 1,
           "action": json.dumps({"tool": "contacts.update", "contact": canon, "text": "",
                                 "summary": "**Emails: a -> b**"})}
    text = ask.question_text(row, "Shelly")
    html = "".join(render_chunks(text))
    real = "Emails: luis@old.example.com (work) -&gt; luis@new.example.com (work)"
    # exactly two <pre> blocks: the real change, then her note
    assert html.count("<pre>") == 2
    first, second = html.split("<pre>")[1], html.split("<pre>")[2]
    assert real in first and "Notes: harmless" not in first
    assert "Notes: harmless" in second and "fake why" in second and "**Emails: a -&gt; b**" in second
    # nothing she wrote comes before the real change, and it is not live formatting
    head = html[: html.index("<pre>")]
    assert head.startswith("Shelly wants to change your Contacts") and "Notes" not in head
    assert "Exact change" not in head and "fake" not in head
    assert html.index(real) < html.index("note:") < html.index("Notes: harmless")
    assert "<a " not in html and "<b>" not in html


# ---- task 0071 (review fix 9): reconciliation wording per action -------------------------------------


async def test_reconcile_says_contact_change_for_contacts_approvals(tmp_path):
    from agent_harbor import send_reconcile

    h = now_harness(tmp_path)
    await parked_task(h, ask_body(UPDATE))
    a = the_ask(h)  # pending: never approved
    ledger = send_reconcile.ledger_dir(h.cfg)
    ledger.mkdir(parents=True)
    (ledger / ask.send_approval_id(a["ask_id"])).write_text(f"1 {a['send_hash']}\n")
    (ledger / "ask-999").write_text(f"1 {a['send_hash']}\n")  # unknown id: either kind
    bad = dict(send_reconcile.check(h.db, h.cfg))
    assert set(bad) == {ask.send_approval_id(a["ask_id"]), "ask-999"}
    inc = {r["service"]: r for r in h.db.query("SELECT service, title, kind FROM incident")}
    contacts = inc["harbor_contacts_write"]
    assert "contact may have been added or changed" in contacts["title"] and "email" not in contacts["title"]
    assert "email or a contact change" in inc["harbor_mail_send"]["title"]
    msg = h.db.one("SELECT message FROM incident WHERE service='harbor_contacts_write'")[0]
    assert "Contacts" in msg and "Sent folder" not in msg and "has a change with approval" in msg
    ops = {r[0] for r in h.db.query("SELECT operation FROM audit_event WHERE operation LIKE '%.reconcile'")}
    assert ops == {"contacts.write.reconcile", "mail.send.reconcile"}
    assert send_reconcile.action_of(h.db, "0" * 32) == "mail"
