"""Task 0109 (M4): sending texts. The catalog tool harbor-messages, contacts resolution, the card
[Send] [Edit] [No] bound to harbor-mac's own payload hash and to the owner, the coordinator checks
(short codes, body cap, switches, access.messages.*, rate limits), the post-send check against
chat.db, and the helper-1.4 fail-closed path (the design notes, 9, 14 items 8
(Python side), 10, 12; NIGHT_HANDOFF_2026-10-29 section 3 decision 3, section 5 item 3).

Nothing here reads the real chat.db, Contacts or the network: chat.db is a fixture built in
tmp_path (test_messages_m1.ChatDB), Contacts and the coordinator are fakes or the test Harness,
and the helper is either a fake script (version gate) or the 1.5 testing build from
test_harbor_mac (HARBOR_MAC_STOP_BEFORE_FRAMEWORK: no framework is ever touched).
"""

from __future__ import annotations

import io
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from phase1_helpers import AUTH, STRANGER, Clock, Harness
from test_ask_tool import btn, callback, message, parked_task, the_ask
from test_harbor_mac import _messages_payloads, binaries, root, run  # noqa: F401 - pytest fixtures
from test_messages_m1 import ChatDB

from agent_harbor import ask
from agent_harbor import harbor_mac as HM
from agent_harbor import messages_card as MC
from agent_harbor import messages_send as M
from agent_harbor.awareness import settings_registry as REG
from agent_harbor.awareness import switches as SW
from agent_harbor.connectors import messages_sent as MSENT
from agent_harbor.connectors import messages_store as MS
from agent_harbor.engine import act
from agent_harbor.worker import ask_park, risky_hook
from agent_harbor.worker import messages_send_worker as W

ROOT = Path(__file__).resolve().parents[1]
P_, SCOPE = "owner", "personal:owner"
ANDY = "+15125550101"
ANDY2 = "+15125550102"
BODY = "Voy 20 min tarde 👍\nOwner"


@pytest.fixture(autouse=True)
def _on(tmp_path, monkeypatch):
    """Night switches as conftest leaves them, except messages_send on (this package)."""
    p = tmp_path / "awareness.json"
    off = {"attention_delivery": False, "summaries": False, "learn": False, "consolidate": False}
    off.update({k: False for k in SW.NIGHT_0099})
    off["messages_send"] = True
    p.write_text(json.dumps(off))
    SW.set_path(p)
    monkeypatch.setenv("HARBOR_ENGINE_CONNECTORS", str(tmp_path / "engine-connectors.json"))
    monkeypatch.delenv("HARBOR_ENGINE_URL", raising=False)
    monkeypatch.delenv("HARBOR_ENGINE_TICKET", raising=False)
    monkeypatch.setattr(MS, "_in_coordinator", lambda: False)  # the test process imports the coordinator
    yield p
    SW.set_path(None)


def now_harness(tmp: Path) -> Harness:
    c = Clock()
    c.t = datetime.now(UTC)  # the helper checks expiry against its own clock
    return Harness(tmp, clock=c, home=tmp / "agent-harbor")


def text_ask(msg: dict | None = None, **over) -> dict:
    raw = {
        "question": "Send this text to Andy?",
        "kind": "approval",
        "why": "You asked me to tell her you are late.",
        "action": {"tool": "messages.send", "text": "(model text, ignored)", "summary": "Late"},
        "message": dict(
            msg or {"to": ANDY, "service": "iMessage", "body": BODY, "name": "Andy", "match": "contact"}
        ),
        "caller": "shelly",
        "scope": "personal",
    }
    raw.update(over)
    return ask_park.sanitize(raw)


def known_contact(h: Harness, handle: str = ANDY, name: str = "Andy") -> None:
    """M1's cache says this handle is a contact (review r2 should-fix 5: only the cache makes a card
    say "from your Contacts")."""
    h.db.conn.execute(
        "INSERT OR IGNORE INTO text_handle (person, scope, handle, sender_kind, contact_name, refreshed_at)"
        " VALUES (?,?,?,?,?,?)",
        (P_, SCOPE, handle, "contact", name, h.db.now()),
    )
    h.db.conn.commit()


def view(h: Harness, approval_id: str):
    return h.db.one(
        "SELECT action, payload_hash, decision, expires_at, used_at FROM harbor_mac_approval"
        " WHERE approval_id=?",
        (approval_id,),
    )


def ctx_for(h: Harness, task_id=None):
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    tid = task_id or h.db.create_task(conv["conversation_id"], "text Andy", "mini-worker")
    return act.CallContext("shelly", SCOPE, P_, "shelly", "chat", tid, conv["conversation_id"])


def record_send(h: Harness, to: str, n: int = 1, outcome: str = "sent") -> None:
    """Ledger rows as the coordinator's check writes them right before the helper (engine_action
    text_send phase check: review r2 should-fix 7 counts these, whatever the report says)."""
    now = M._now_iso()  # the limits count against the wall clock
    for i in range(n):
        h.db.conn.execute(
            "INSERT INTO engine_action (caller, scope, owner, origin, type, payload, payload_hash,"
            " idempotency_key, decision, state, result, created_at, updated_at)"
            " VALUES ('shelly', ?, 'owner', 'chat', 'text_send', ?, 'h', ?, 'tell', 'done', ?, ?, ?)",
            (
                SCOPE,
                json.dumps({"phase": "check", "recipient": to, "approval": f"x-{to}-{i}-{time.time_ns()}"}),
                f"k-{to}-{i}-{time.time_ns()}",
                json.dumps({"text": "x", "data": {"outcome": outcome, "counted": int(outcome in M.COUNTED)}}),
                now,
                now,
            ),
        )
    h.db.conn.commit()


# ---- settings, contract, switches -----------------------------------------------------------------


def test_settings_defaults_and_text_reply_stays_ask():
    for key, want in (
        ("access.messages.read", "on"),
        ("access.messages.send", True),
        ("access.messages.groups", True),
        ("access.messages.sms", True),
        ("messages.reply_nudge_h", 3),
        ("messages.important", []),
    ):
        assert REG.default(key) == want, key
    assert "text_reply" in REG.RISKY_TYPES
    for v in ("silent", "tell", "auto"):
        with pytest.raises(ValueError):
            REG.validate("autonomy.text_reply", v)


def test_payload_is_the_helpers_and_needs_person_and_scope():
    p = M.payload(P_, SCOPE, to=ANDY, body=BODY)
    assert p == {"action": "messages.send", "to": ANDY, "chat": "", "service": "iMessage", "body": BODY}
    assert HM.payload_hash(p) == HM.messages_hash(to=ANDY, service="iMessage", body=BODY)
    with pytest.raises(ValueError):
        M.payload("", SCOPE, to=ANDY, body=BODY)
    with pytest.raises(HM.PayloadError) as e:
        M.payload(P_, SCOPE, to="72345", body="STOP")
    assert e.value.error == "recipient_short_code"


def test_switch_hard_off_and_access_settings_refuse(tmp_path, _on):
    h = Harness(tmp_path / "h")
    obj = {"to": ANDY, "service": "iMessage", "body": "hi", "name": "Andy", "match": "contact"}
    assert M.check_proposal(h.db.conn, P_, SCOPE, obj)[0] is not None
    _on.write_text(json.dumps({"messages_send": False}))
    SW.default()._refresh()
    t, why = M.check_proposal(h.db.conn, P_, SCOPE, obj)
    assert t is None and "switched off" in why
    _on.write_text("{}")
    Path(tmp_path / "engine-connectors.json").write_text(json.dumps({"messages_send": False}))
    t, why = M.check_proposal(h.db.conn, P_, SCOPE, obj)
    assert t is None and "engine-connectors" in why
    Path(tmp_path / "engine-connectors.json").unlink()
    M.turn_send_off(h.db.conn, P_, SCOPE, "test")
    t, why = M.check_proposal(h.db.conn, P_, SCOPE, obj)
    assert t is None and "access.messages.send" in why


# ---- the card ---------------------------------------------------------------------------------------


async def test_card_shows_the_hashed_text_send_edit_no_and_only_owner_answers(tmp_path):
    h = now_harness(tmp_path)
    known_contact(h)
    tid, c, _ = await parked_task(h, text_ask())
    a = the_ask(h)
    assert h.db.task(tid)["status"] == "waiting_for_approval"
    action = json.loads(a["action"])
    assert action["text"] == MC.render(action["message"]) and "(model text" not in action["text"]
    assert a["send_action"] == "messages.send"
    assert a["send_hash"] == HM.messages_hash(to=ANDY, service="iMessage", body=BODY)
    text = h.bot.sent()[-1]["text"]
    for part in ("Andy", "+1 512 555 0101", "iMessage", "Voy 20 min tarde"):
        assert part in text, part
    assert "Warning" not in text
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    labels = [b["text"] for row in json.loads(markup)["inline_keyboard"] for b in row]
    assert labels[:3] == ["Send", "Edit", "No"]
    aid = ask.send_approval_id(a["ask_id"])
    assert view(h, aid)["decision"] == "pending"
    # a stranger cannot approve
    _, ok = h.service.asks.answer(STRANGER, STRANGER, "private", a["ask_id"], "a", a["payload_hash"][:12])
    assert not ok and view(h, aid)["decision"] == "pending"
    await h.gw.handle_update(callback(h, btn(markup, "Send")))
    assert view(h, aid)["decision"] == "approved"
    lease = c.post("/v1/lease/next").json()["task"]
    # review r2 should-fix 8: the resume carries the approval id only, never the JSON to retype
    assert f"harbor-messages send --approval {aid}\n" in lease["prompt"]
    assert "--input" not in lease["prompt"].split("He tapped Send", 1)[1]
    assert (
        json.dumps(MC.helper_input(action["message"]), ensure_ascii=False, sort_keys=True)
        not in lease["prompt"]
    )
    # the coordinator's own check accepts exactly this payload, from the owner
    p = M.payload(P_, SCOPE, to=ANDY, body=BODY)
    assert M.check_send(h.db.conn, P_, SCOPE, aid, p, owner_user_id=AUTH) is None
    assert "owner" in M.check_send(h.db.conn, P_, SCOPE, aid, p, owner_user_id=STRANGER)


async def test_typed_number_card_carries_the_warning_line(tmp_path):
    h = now_harness(tmp_path)
    await parked_task(
        h,
        text_ask(
            {
                "to": "+15125550177",
                "service": "iMessage",
                "body": "hola",
                "match": "typed",
                "name": "Somebody",
            }
        ),
    )
    a = the_ask(h)
    msg = json.loads(a["action"])["message"]
    assert msg["match"] == "typed" and "name" not in msg  # a typed number never carries a name
    text = h.bot.sent()[-1]["text"]
    assert "Warning: +1 512 555 0177 is not in your Contacts" in text
    assert "typed, not in your Contacts" in text


async def test_a_contact_claim_m1_saw_as_unknown_is_shown_as_typed(tmp_path):
    h = now_harness(tmp_path)
    h.db.conn.execute(
        "INSERT INTO text_handle (person, scope, handle, sender_kind, refreshed_at) VALUES (?,?,?,?,?)",
        (P_, SCOPE, ANDY, "unknown", h.db.now()),
    )
    h.db.conn.commit()
    await parked_task(h, text_ask())
    assert "Warning:" in h.bot.sent()[-1]["text"]


@pytest.mark.parametrize(
    "msg,word",
    [
        ({"to": "72345", "service": "iMessage", "body": "STOP"}, "short codes"),
        ({"to": "12345678", "service": "SMS", "body": "YES"}, "short codes"),
        ({"to": ANDY, "service": "iMessage", "body": "x" * 1001}, "longer than 1000"),
        ({"to": ANDY, "service": "iMessage", "body": "   "}, "empty"),
        ({"to": ANDY, "service": "WhatsApp", "body": "hi"}, "service"),
        ({"to": ANDY, "chat": "iMessage;+;chat1", "service": "iMessage", "body": "hi"}, "exactly one"),
        ({"chat": "iMessage;+;chat1", "service": "iMessage", "body": "hi"}, "participants"),
    ],
)
async def test_coordinator_refuses_bad_texts_and_never_parks(tmp_path, msg, word):
    h = now_harness(tmp_path)
    tid, _, _ = await parked_task(h, text_ask(msg))
    assert h.db.task(tid)["status"] == "completed"
    assert any("refused" in m["text"] and word in m["text"] for m in h.bot.sent()), h.bot.sent()[-1]["text"]


async def test_messages_send_approval_without_the_message_field_is_refused(tmp_path):
    h = now_harness(tmp_path)
    body = text_ask()
    body.pop("message")
    tid, _, _ = await parked_task(h, body)
    assert h.db.task(tid)["status"] == "completed"
    assert any("needs the" in m["text"] and "message" in m["text"] for m in h.bot.sent())


async def test_edit_reply_makes_a_new_card_and_no_sends_nothing(tmp_path):
    h = now_harness(tmp_path)
    tid, c, thread = await parked_task(h, text_ask())
    first = the_ask(h)
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    note, ok = h.service.asks.answer(AUTH, AUTH, "private", first["ask_id"], "c", first["payload_hash"][:12])
    assert not ok and "new text" in note
    note, ok = h.service.asks.answer(AUTH, AUTH, "private", first["ask_id"], None, None, text="Llego en 10")
    assert ok, note
    old, new = h.db.one("SELECT * FROM ask_request WHERE ask_id=?", (first["ask_id"],)), the_ask(h)
    assert old["status"] == "cancelled" and new["ask_id"] != old["ask_id"]
    assert new["send_hash"] == HM.messages_hash(to=ANDY, service="iMessage", body="Llego en 10")
    assert new["session_id"] == old["session_id"] and h.db.task(tid)["status"] == "waiting_for_approval"
    assert view(h, ask.send_approval_id(old["ask_id"]))["decision"] == "cancelled"
    await h.gw.flush_outbox()
    assert "Llego en 10" in h.bot.sent()[-1]["text"]
    # [No] on the new card: rejected, the session is told not to send
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask' ORDER BY id DESC LIMIT 1")[
        0
    ]
    await h.gw.handle_update(callback(h, btn(markup, "No")))
    assert view(h, ask.send_approval_id(new["ask_id"]))["decision"] == "rejected"
    lease = c.post("/v1/lease/next").json()["task"]
    assert "tapped No" in lease["prompt"] and "harbor-messages send" not in lease["prompt"]
    assert message  # (imported helper kept for symmetry with test_ask_tool)


# ---- parity with the helper (acceptance 8, Python side) ------------------------------------------


def test_card_payload_hash_equals_the_helper_hash_for_20_payloads(binaries, root, tmp_path):  # noqa: F811
    h = Harness(tmp_path / "h")
    for p in _messages_payloads():
        obj = {**p, "name": "Andy", "match": "contact"}
        if p.get("chat"):
            obj = {**p, "participants": [ANDY, ANDY2]}
        t, why = M.check_proposal(h.db.conn, P_, SCOPE, obj)
        assert t is not None, (p, why)
        code, out = run(
            binaries["testing"],
            root,
            "messages",
            "hash",
            "--input",
            "-",
            stdin=json.dumps(MC.helper_input(t)),
        )
        assert code == 0 and out["payload_hash"] == MC.send_hash(t), (p, out)
        # the CLI's own `hash` agrees (it is the same function, never a second implementation)
        buf = io.StringIO()
        assert (
            W.main(
                ["hash", "--input", "-"],
                env={},
                stdin=io.StringIO(json.dumps(MC.helper_input(t))),
                stdout=buf,
            )
            == 0
        )
        assert json.loads(buf.getvalue())["payload_hash"] == out["payload_hash"]


async def test_helper_accepts_the_approved_text_once_and_refuses_a_tampered_one(tmp_path, binaries):  # noqa: F811
    h = now_harness(tmp_path)
    hroot = h.cfg.home  # HARBOR_MAC_ROOT: data/agent.sqlite is the coordinator's database
    await parked_task(h, text_ask())
    a = the_ask(h)
    aid = ask.send_approval_id(a["ask_id"])
    good = {"to": ANDY, "service": "iMessage", "body": BODY}

    def helper(payload, *extra):
        return run(
            binaries["testing"],
            hroot,
            "messages",
            "send",
            "--approval",
            aid,
            *extra,
            "--input",
            "-",
            stdin=json.dumps(payload, ensure_ascii=False),
        )

    assert helper(good, "--check-only")[1]["error"] == "approval_not_approved"
    markup = h.db.one("SELECT reply_markup FROM outbound_message WHERE kind='ask'")[0]
    await h.gw.handle_update(callback(h, btn(markup, "Send")))
    code, out = helper(good, "--check-only")
    assert code == 0 and out["valid"] is True and out["payload_hash"] == a["send_hash"], out
    for changed in ({**good, "to": ANDY2}, {**good, "body": BODY + "!"}, {**good, "service": "SMS"}):
        code, out = helper(changed, "--check-only")
        assert code == 4 and out["error"] == "approval_payload_mismatch", (changed, out)
        p = M.payload(P_, SCOPE, **changed)
        assert "changed after the approval" in M.check_send(h.db.conn, P_, SCOPE, aid, p, owner_user_id=AUTH)
    code, out = helper({"to": "72345", "service": "SMS", "body": "STOP"}, "--check-only")
    assert code == 4 and out["error"] == "recipient_short_code"
    code, out = helper(good)  # every pure check passed; stops before the AppleEvent
    assert code == 9, out


# ---- the engine op ---------------------------------------------------------------------------------


def test_engine_op_phases(tmp_path):
    h = Harness(tmp_path / "h")
    desk = h.service.engine_desk
    ctx = ctx_for(h)
    out = desk.call(ctx, "text_send", {"to": ANDY, "body": BODY, "name": "Andy", "match": "contact"})
    assert out.status == "ok", out.text
    assert out.data["payload_hash"] == HM.messages_hash(to=ANDY, service="iMessage", body=BODY)
    assert out.data["ask"]["message"]["to"] == ANDY and out.data["ask"]["kind"] == "approval"
    assert desk.call(ctx, "text_send", {"to": "72345", "body": "STOP"}).status == "refused"
    # check without an approval, or with an unknown one: refused
    no = desk.call(ctx, "text_send", {"phase": "check", "to": ANDY, "body": BODY})
    assert no.status == "refused" and "tap on the card" in no.text
    unk = desk.call(ctx, "text_send", {"phase": "check", "approval": "ask-999", "to": ANDY, "body": BODY})
    assert unk.status == "refused" and "unknown approval" in unk.text
    rep = desk.call(
        ctx,
        "text_send",
        {
            "phase": "report",
            "approval": "ask-999",
            "to": ANDY,
            "body": BODY,
            "report": {"helper_code": 0, "check": {"state": "right"}},
        },
    )
    assert rep.status == "refused"


# ---- recipient resolution (worker CLI) -------------------------------------------------------------


class FakePorts:
    """Contacts, chat.db, helper and coordinator replaced; the CLI logic is real."""

    def __init__(self, people=None, engine=None, helper=None, sent=None, ask_file=None):
        self.people = people or {}
        self._engine = engine
        self._helper = helper or (lambda cmd, params, approval: (0, {"ok": True}))
        self._sent = sent or (
            lambda p, since: {"state": "right", "guid": "G-1", "at": "2026-10-30T02:00:00Z"}
        )
        self.asks: list[dict] = []
        self.engine_calls: list[dict] = []
        self.helper_calls: list[tuple] = []

    def contacts_search(self, q):
        return [
            {"id": cid, "name": p["name"]} for cid, p in self.people.items() if q.lower() in p["name"].lower()
        ]

    def contacts_get(self, cid):
        p = self.people[cid]
        return {
            "id": cid,
            "name": p["name"],
            "phones": [{"number": n, "label": lab} for n, lab in p["phones"]],
            "emails": [],
        }

    def contacts_who(self, value):
        return [
            {"id": cid, "name": p["name"]}
            for cid, p in self.people.items()
            if any(MS.normalize_handle(n) == value for n, _ in p["phones"])
        ]

    def own_addresses(self):
        return ["owner@example.com"]

    def chat_info(self, person, scope, chat):
        return {
            "exists": True,
            "group": True,
            "name": "Familia",
            "service": "iMessage",
            "participants": [ANDY, ANDY2],
            "from_me": 3,
        }

    def last_service(self, person, scope, handle):
        return None

    def find_sent(self, person, scope, p, since):
        return self._sent(p, since)

    def helper(self, cmd, params, approval=None):
        self.helper_calls.append((cmd, params, approval))
        return self._helper(cmd, params, approval)

    def engine(self, args):
        self.engine_calls.append(args)
        return self._engine(args) if self._engine else None

    def write_ask(self, body):
        why = ask.check_request(
            str(body.get("question")),
            list(body.get("options") or []),
            bool(body.get("allow_free_text")),
            body.get("kind", "question"),
            body.get("action"),
        )
        if why:
            return why
        self.asks.append(body)
        return None


def cli(ports, *argv, stdin="") -> tuple[int, dict]:
    buf = io.StringIO()
    code = W.main(list(argv), env={"HARBOR_SCOPE": SCOPE}, ports=ports, stdin=io.StringIO(stdin), stdout=buf)
    return code, json.loads(buf.getvalue())


def desk_engine(h: Harness, ctx):
    return lambda args: (200, h.service.engine_desk.call(ctx, "text_send", args).to_json())


def test_contacts_ambiguous_name_becomes_an_ask_question(tmp_path):
    people = {"C1": {"name": "Andy Luna", "phones": [(ANDY, "mobile"), ("(512) 555-0102", "work")]}}
    ports = FakePorts(people)
    code, out = cli(ports, "propose", "--to", "Andy", "--body", "Voy tarde")
    assert code == 0 and out["asked"] is True and len(out["options"]) == 2, out
    q = ports.asks[-1]
    assert q["kind"] == "question" and not q["allow_free_text"] and len(q["options"]) == 2
    assert any("+1 512 555 0102" in o for o in q["options"])
    assert ports.engine_calls == [] and ports.helper_calls == []  # nothing proposed, nothing sent


def test_one_contact_number_goes_to_a_card_and_typed_number_gets_the_warning(tmp_path):
    h = Harness(tmp_path / "h")
    known_contact(h)
    ctx = ctx_for(h)
    people = {"C1": {"name": "Andy", "phones": [(ANDY, "mobile")]}}
    ports = FakePorts(people, engine=desk_engine(h, ctx))
    code, out = cli(ports, "propose", "--to", "andy", "--body-file", "-", stdin=BODY)
    assert code == 0 and out["card"] is True and "warning" not in out, out
    card = ports.asks[-1]
    assert (
        card["kind"] == "approval" and card["message"]["to"] == ANDY and card["message"]["match"] == "contact"
    )
    assert out["payload_hash"] == HM.messages_hash(to=ANDY, service="iMessage", body=BODY)
    # the card the CLI writes is the one the coordinator accepts and renders
    assert ask_park.sanitize(card)["message"] == card["message"]
    code, out = cli(ports, "propose", "--to", "(512) 555-0177", "--body", "hola")
    assert code == 0 and ports.asks[-1]["message"]["match"] == "typed"
    assert out["warning"].startswith("Warning: +1 512 555 0177 is not in your Contacts")
    # a number that is in Contacts is a contact, by number too
    cli(ports, "propose", "--to", "512-555-0101", "--body", "hola")
    assert ports.asks[-1]["message"]["match"] == "contact" and ports.asks[-1]["message"]["name"] == "Andy"


@pytest.mark.parametrize("to", ["72345", "12345678", "282-828"])
def test_short_codes_are_refused_before_anything(to):
    ports = FakePorts()
    code, out = cli(ports, "propose", "--to", to, "--body", "STOP")
    assert code == 4 and out["error"] == "recipient_short_code", out
    assert ports.engine_calls == [] and ports.asks == []


def test_unknown_name_and_no_engine(tmp_path):
    code, out = cli(FakePorts(), "propose", "--to", "Nadie", "--body", "hola")
    assert code == 6 and out["error"] == "not_in_contacts"
    code, out = cli(FakePorts(), "propose", "--to", ANDY, "--body", "hola")
    assert code == 3 and out["error"] == "no_engine"
    code, out = cli(FakePorts(), "propose", "--to", ANDY, "--body", "x" * 1001)
    assert code == 4 and out["error"] == "body_too_long"


# ---- send: helper 1.4 fails closed; the full path with a 1.5 fake --------------------------------


def _fake_helper(path: Path, version: str, marker: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"#!/bin/sh\n# <key>CFBundleShortVersionString</key>\t<string>{version}</string>\n"
        f'echo "$*" >> \'{marker}\'\ncat > /dev/null\nprintf \'{{"ok": true, "sent": true}}\\n\'\n'
    )
    path.chmod(0o755)
    return path


def approved_text(h: Harness, ctx, body: str = BODY, to: str = ANDY) -> str:
    """An approved chat card for (to, body) in ctx's task, as AskDesk leaves it after [Send]."""
    known_contact(h)
    # review r2b should-fix 2: an approval is used only by its own task, so the card goes on ctx's
    # task; a second card for the same ctx gets a new task (one open card per task,
    # ask_request_one_open)
    busy = h.db.one(
        "SELECT 1 FROM ask_request WHERE task_id=? AND status IN ('pending','answered')", (ctx.task_id,)
    )
    if busy is not None:
        ctx = ctx_for(h)
    t, why = M.check_proposal(
        h.db.conn,
        P_,
        SCOPE,
        {"to": to, "service": "iMessage", "body": body, "match": "contact", "name": "Andy"},
    )
    assert t is not None, why
    now = datetime.now(UTC)
    iso = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    cur = h.db.conn.execute(
        "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, scope, kind, question, action,"
        " payload_hash, status, answer_choice, answered_by, answered_at, created_at, expires_at, send_hash,"
        " send_action) VALUES (?,?,?,?,?, 'approval', 'Send?', ?, 'h', 'answered', 'approve', ?, ?, ?, ?, ?,"
        " 'messages.send')",
        (
            ctx.task_id,
            ctx.conversation_id,
            "mini-worker",
            "shelly",
            "personal",
            json.dumps({"tool": "messages.send", "text": MC.render(t), "message": t}),
            f"telegram:{AUTH}",
            iso,
            iso,
            (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            MC.send_hash(t),
        ),
    )
    h.db.conn.commit()
    return ask.send_approval_id(cur.lastrowid)


def test_live_send_with_helper_1_4_fails_closed_as_needs_setup(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    marker = tmp_path / "ran"
    helper = _fake_helper(tmp_path / "libexec" / "harbor-mac", "1.4.0", marker)
    real = W.WorkerPorts({"HARBOR_MAC_BIN": str(helper)})
    ports = FakePorts(engine=desk_engine(h, ctx))
    ports.helper = real.helper  # the real invoker and version gate; never runs a 1.4 binary
    code, out = W.send(ports, P_, SCOPE, aid, M.payload(P_, SCOPE, to=ANDY, body=BODY))
    assert code == 3 and out["needs_setup"] is True and out["error"] == "helper_too_old", out
    assert out["installed"] == "1.4.0" and out["needs"] == "1.5.0"
    assert not marker.exists()  # the helper never ran
    assert (
        out["outcome"] == "needs_setup" and out["recorded"] is True and "Nothing went out" in out["message"]
    )
    row = h.db.one(
        "SELECT result FROM engine_action WHERE type='text_send' AND json_extract(payload,"
        " '$.phase')='report'"
    )
    assert json.loads(row[0])["data"]["counted"] == 0  # not a send for the limits
    # F1's classifier sees exit 3 helper_too_old as needs_setup
    from agent_harbor import failures as F

    assert (
        F.classify({"error_text": json.dumps(out), "last_message": out["message"], "exit_code": 3})
        is F.CauseClass.NEEDS_SETUP
    )


def test_full_send_with_a_1_5_helper_checks_then_sends_then_reports(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    marker = tmp_path / "ran"
    helper = _fake_helper(tmp_path / "libexec" / "harbor-mac", "1.5.0", marker)
    real = W.WorkerPorts({"HARBOR_MAC_BIN": str(helper)})
    ports = FakePorts(engine=desk_engine(h, ctx))
    ports.helper = real.helper
    code, out = cli(
        ports,
        "send",
        "--approval",
        aid,
        "--input",
        "-",
        stdin=json.dumps({"to": ANDY, "service": "iMessage", "body": BODY}, ensure_ascii=False),
    )
    assert code == 0 and out["ok"] and out["outcome"] == "sent", out
    assert out["message"].startswith("Sent to Andy ")
    assert marker.read_text().strip() == f"messages send --approval {aid} --input -"
    assert [c["phase"] for c in ports.engine_calls] == ["check", "report"]
    assert h.db.one("SELECT send_used_at FROM ask_request WHERE ask_id=?", (int(aid[4:]),))[0] is not None
    # used: a second send is refused by the coordinator before the helper
    code, out = cli(
        ports,
        "send",
        "--approval",
        aid,
        "--input",
        "-",
        stdin=json.dumps({"to": ANDY, "service": "iMessage", "body": BODY}, ensure_ascii=False),
    )
    assert code == 4 and "already used" in out["message"], out
    assert len(marker.read_text().splitlines()) == 1


def test_tampered_payload_after_approval_is_refused_before_the_helper(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    ports = FakePorts(engine=desk_engine(h, ctx))
    for changed in (
        {"to": ANDY2, "body": BODY},
        {"to": ANDY, "body": BODY + " (y trae vino)"},
        {"to": ANDY, "body": BODY, "service": "SMS"},
    ):
        code, out = cli(
            ports,
            "send",
            "--approval",
            aid,
            "--input",
            "-",
            stdin=json.dumps({"service": "iMessage", **changed}, ensure_ascii=False),
        )
        assert code == 4 and "changed after the approval" in out["message"], out
    assert ports.helper_calls == []
    code, out = cli(
        ports, "send", "--input", "-", stdin=json.dumps({"to": ANDY, "service": "iMessage", "body": BODY})
    )
    assert code == 4 and out["error"] == "needs_approval"


# ---- post-send check (acceptance 10) --------------------------------------------------------------


@pytest.fixture
def chatdb(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    state = tmp_path / "state"
    db.msg(ANDY, "earlier")  # a 1:1 chat with Andy exists
    db.msg(ANDY2, "hola")  # and one with someone else
    db.msg("+15125550103", "hi", group="iMessage;+;chat777")
    db.conn.commit()
    assert MS.schema_check(db.path, state_dir=state).ok
    return db, state


def test_find_sent_right_wrong_none(chatdb):
    db, state = chatdb
    since = time.time()
    kw = {"path": db.path, "state_dir": state, "wait_s": 0}
    assert MSENT.find_sent(P_, SCOPE, to=ANDY, body=BODY, since=since, **kw).data["state"] == "none"
    db.msg(ANDY, BODY, from_me=1)
    db.conn.commit()
    got = MSENT.find_sent(P_, SCOPE, to=ANDY, body=BODY, since=since, **kw).data
    assert got["state"] == "right" and got["guid"] and got["chat_guid"] == f"iMessage;-;{ANDY}"
    db.msg(ANDY2, "otro texto", from_me=1)
    db.conn.commit()
    got = MSENT.find_sent(P_, SCOPE, to=ANDY, body="otro texto", since=since, **kw).data
    assert got["state"] == "wrong" and got["handle"] == ANDY2
    db.msg("+15125550103", "al grupo", from_me=1, group="iMessage;+;chat777")
    db.conn.commit()
    ok = MSENT.find_sent(P_, SCOPE, chat="iMessage;+;chat777", body="al grupo", since=since, **kw).data
    assert ok["state"] == "right"
    # a text older than the send is never taken for it
    assert MSENT.find_sent(P_, SCOPE, to=ANDY, body="earlier", since=since, **kw).data["state"] == "none"
    # no text leaves the child: only hashes are compared, the reply has no words
    assert "al grupo" not in json.dumps(ok)
    info = MSENT.chat_info(P_, SCOPE, "iMessage;+;chat777", path=db.path, state_dir=state).data
    assert info["group"] and info["from_me"] == 1 and info["participants"] == ["+15125550103"]


def test_find_sent_refuses_before_the_schema_check(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    with pytest.raises(MS.MessagesStoreNotChecked):
        MSENT.find_sent(
            P_, SCOPE, to=ANDY, body="x", since=0, path=db.path, state_dir=tmp_path / "none", wait_s=0
        )


def _report(state: str, **check) -> dict:
    return {"helper_code": 0, "check": {"state": state, **check}}


def test_post_send_check_right_wrong_none(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    p = {"to": ANDY, "service": "iMessage", "body": BODY}
    aid = approved_text(h, ctx)
    r = M.post_send_check(
        h.db, P_, SCOPE, aid, payload=p, report=_report("right", guid="G-9", at="2026-10-30T19:32:00Z")
    )
    assert r.ok and r.data["outcome"] == "sent" and r.text.startswith("Sent to Andy ")
    assert h.db.one("SELECT external_id FROM engine_action WHERE type='text_send'")[0] == "G-9"
    # the same report again: recorded once, never re-applied
    again = M.post_send_check(h.db, P_, SCOPE, aid, payload=p, report=_report("wrong", handle=ANDY2))
    assert again.data["outcome"] == "sent" and h.db.one("SELECT COUNT(*) FROM engine_action")[0] == 1
    # not seen in 30 s: outcome_unknown, no retry (the approval is burnt)
    aid2 = approved_text(h, ctx, body="segundo")
    r = M.post_send_check(h.db, P_, SCOPE, aid2, payload={**p, "body": "segundo"}, report=_report("none"))
    assert not r.ok and r.data["outcome"] == "outcome_unknown" and "will not retry" in r.text
    assert view(h, aid2)["used_at"] is not None
    # another chat: incident, access.messages.send off at once, he is told which chat
    aid3 = approved_text(h, ctx, body="tercero")
    r = M.post_send_check(
        h.db,
        P_,
        SCOPE,
        aid3,
        payload={**p, "body": "tercero"},
        report=_report("wrong", handle=ANDY2, chat_guid=f"iMessage;-;{ANDY2}"),
    )
    assert (
        r.data["outcome"] == "wrong_chat"
        and "+1 512 555 0102" in r.text
        and "turned sending texts off" in r.text
    )
    from agent_harbor.awareness import settings as S

    assert S.effective(h.db.conn, P_, SCOPE, "access.messages.send") is False
    inc = h.db.one("SELECT * FROM incident WHERE service='harbor_messages'")
    assert inc is not None and inc["severity"] == "critical" and "wrong person" in inc["title"]
    t, why = M.check_proposal(
        h.db.conn, P_, SCOPE, {"to": ANDY, "service": "iMessage", "body": "hola", "match": "contact"}
    )
    assert t is None and "access.messages.send" in why
    # a report for a payload that was not approved is refused
    bad = M.post_send_check(h.db, P_, SCOPE, aid3, payload={**p, "body": "otro"}, report=_report("right"))
    assert not bad.ok and bad.data["error"] == "refused"


def test_engine_report_phase_tells_the_line_and_is_recorded_once(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx)
    args = {"phase": "report", "approval": aid, "to": ANDY, "body": BODY, "report": _report("none")}
    out = h.service.engine_desk.call(ctx, "text_send", args)
    assert out.status == "ok" and out.data["outcome"] == "outcome_unknown"
    out2 = h.service.engine_desk.call(ctx, "text_send", {**args, "report": _report("right")})
    assert out2.data["outcome"] == "outcome_unknown"  # the first report stands
    assert h.db.one("SELECT COUNT(*) FROM engine_action WHERE type='text_send'")[0] == 1


# ---- rate limits (acceptance 12) -------------------------------------------------------------------


def test_no_count_limit_on_texts(tmp_path):
    """Task 0143b: no per-recipient-hour or per-day text cap (was 3 and 20); every send still needs
    his approval tap, which is checked right before the helper."""
    h = Harness(tmp_path / "h")
    obj = {"to": ANDY, "service": "iMessage", "body": "hola", "match": "contact"}
    record_send(h, ANDY, 10)
    assert M.check_proposal(h.db.conn, P_, SCOPE, obj)[0] is not None
    for i in range(30):
        record_send(h, f"+1512555{1000 + i}", 1)
    t, why = M.check_proposal(h.db.conn, P_, SCOPE, {**obj, "to": "+15125559999"})
    assert t is not None, why
    assert not hasattr(M, "PER_DAY") and not hasattr(M, "rate_reason")


# ---- M2's propose API --------------------------------------------------------------------------------


def test_propose_api_returns_or_parks_the_card(tmp_path):
    h = Harness(tmp_path / "h")
    r = M.propose(h.db.conn, P_, SCOPE, to=ANDY, body="hola", name="Andy", match="contact")
    assert r.ok and r.data["ask"]["message"]["to"] == ANDY and "parked" not in r.data
    assert r.data["payload_hash"] == HM.messages_hash(to=ANDY, service="iMessage", body="hola")
    bad = M.propose(h.db.conn, P_, SCOPE, to="72345", body="STOP")
    assert not bad.ok and bad.data["error"] == "refused" and "short codes" in bad.text
    # with the AskDesk and a chat task: posted at once, the task parks
    ctx = ctx_for(h)
    r = M.propose(
        h.db,
        P_,
        SCOPE,
        to=ANDY,
        body="hola",
        name="Andy",
        match="contact",
        asks=h.service.asks,
        task_id=ctx.task_id,
        agent_id="mini-worker",
    )
    assert r.ok and r.data["parked"], r.text
    a = the_ask(h)
    assert a["send_action"] == "messages.send" and a["send_hash"] == r.data["payload_hash"]
    assert h.db.task(ctx.task_id)["status"] == "waiting_for_approval"


# ---- the catalog tool and the risky hook ---------------------------------------------------------


def test_manifest_and_wrapper():
    man = json.loads((ROOT / "tools" / "messages" / "manifest.json").read_text())
    assert man["name"] == "messages" and man["enabled"] and man["agents"] == ["shelly"]
    assert man["scopes"] == ["personal"] and "YOU CAN SEND TEXTS" in man["description"]
    assert "never tell Owner you cannot" in man["description"]
    wrapper = (ROOT / "tools" / "messages" / "bin" / "harbor-messages").read_text()
    assert "agent_harbor.worker.messages_send_worker" in wrapper
    assert "osascript" not in wrapper and "chat.db" not in wrapper.split("\n# ")[-1]


RULES_FILE = ROOT / "config" / "risky-actions.json"


def _hits(tool: str, text: str) -> list[str]:
    rules, warnings = risky_hook.load_rules(str(RULES_FILE))
    assert not warnings
    return [r["id"] for r in rules if r["mode"] == "block" and risky_hook.matches(r, tool, text)]


@pytest.mark.parametrize(
    "cmd",
    [
        'osascript -e \'tell application "Messages" to send "hi" to buddy "+15125550101"\'',
        "sqlite3 ~/Library/Messages/chat.db 'select text from message'",
        "python3 -c \"import sqlite3; sqlite3.connect('chat.db')\"",
        "open -b com.apple.MobileSMS",
        'osascript -l JavaScript -e \'Application("Messages").send("x")\'',
    ],
)
def test_risky_rule_blocks_messages_scripting(cmd):
    assert "16-messages-direct" in _hits("Bash", cmd), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "harbor-messages propose --to Andy --body 'Voy tarde'",
        "harbor-messages send --approval ask-3 --input - < /tmp/t.json",
        "harbor-mail recent --days 2",
    ],
)
def test_risky_rule_leaves_the_tool_alone(cmd):
    assert "16-messages-direct" not in _hits("Bash", cmd), cmd


def test_sqlite_rows_never_hold_the_body_outside_the_ask(tmp_path):
    h = Harness(tmp_path / "h")
    ctx = ctx_for(h)
    aid = approved_text(h, ctx, body="secreto del texto")
    M.post_send_check(
        h.db,
        P_,
        SCOPE,
        aid,
        payload={"to": ANDY, "service": "iMessage", "body": "secreto del texto"},
        report=_report("right", guid="G-1"),
    )
    for row in h.db.conn.execute("SELECT payload, result FROM engine_action"):
        assert "secreto" not in (row[0] or "") + (row[1] or "")
    assert sqlite3  # stdlib kept for the fixture builder
