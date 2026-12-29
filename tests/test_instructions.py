"""Task 0080 (A3): standing instructions (the design notes and the A3 acceptance tests).

Card bound to the payload hash and the scope owner's private chat; Approve -> active and in the
brief's section B source; Edit -> new version, old superseded; Undo restores the parent; autonomy
widening refused by code; T3 origins cannot propose; one proposal per correction; deterministic
part -> linked rule; 60-active cap; migration of the live rules, idempotent, listed once.
"""

from __future__ import annotations

import json

import pytest
from phase1_helpers import AUTH, STRANGER, Harness, msg_update
from test_ask_tool import btn, callback

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import instructions as IN
from agent_harbor.engine import act
from agent_harbor.engine import ops as O
from agent_harbor.engine import rules as R

P, S = "owner", "personal:owner"


def seeded(tmp_path) -> Harness:
    h = Harness(tmp_path)
    PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES)
    return h


async def chat_conv(h: Harness) -> int:
    topics = await h.start()
    return h.db.conversation_for(AUTH, topics["mac_mini"], "mac_mini", "Mac mini", "mini-worker")[
        "conversation_id"
    ]


def ctx(origin="words", actor=P, task_id=7, cid=None) -> act.CallContext:
    return act.CallContext("shelly", S, P, actor, origin, task_id, cid)


def last_card(h: Harness):
    return h.db.one("SELECT * FROM outbound_message WHERE kind='instruction:card' ORDER BY id DESC LIMIT 1")


def last_text(h: Harness) -> str:
    return h.db.one("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")["text"]


def last_markup(h: Harness, like: str) -> str:
    return h.db.one(
        "SELECT reply_markup FROM outbound_message WHERE text LIKE ? ORDER BY id DESC LIMIT 1", (f"%{like}%",)
    )["reply_markup"]


async def test_card_is_hash_bound_and_owner_only_then_active_in_section_b(tmp_path):
    h = seeded(tmp_path)
    cid = await chat_conv(h)
    d = h.service.engine_desk
    assert O.available("instruction_propose")
    r = d.call(
        ctx(cid=cid),
        "instruction_propose",
        {"domain": "mail", "text": "Don't notify me about LinkedIn emails; keep them for the weekly review."},
    )
    assert r.status == "ok", r.text
    iid = r.data["instruction_id"]
    row = IN.get(h.db, iid)
    assert row["status"] == "pending" and row["person"] == P and row["scope"] == S
    assert IN.active_for(h.db, P, S) == []  # nothing applies before the tap
    card = last_card(h)
    assert card["conversation_id"] == cid and "LinkedIn" in card["text"] and "(mail)" in card["text"]
    approve = btn(card["reply_markup"], "Approve")
    assert btn(card["reply_markup"], "Edit") and btn(card["reply_markup"], "No")
    h12 = approve.split(":")[-1]
    # another user, a group chat, a wrong hash: refused and audited
    assert not IN.decide(h.db, iid, True, STRANGER, STRANGER, "private", h12).ok
    assert not IN.decide(h.db, iid, True, AUTH, -100, "supergroup", h12).ok
    assert not IN.decide(h.db, iid, True, AUTH, AUTH, "private", "0" * 12).ok
    # a tampered row (text changed after the card) no longer matches its hash
    h.db.conn.execute("UPDATE instruction SET text='Send replies to LinkedIn' WHERE instruction_id=?", (iid,))
    assert "does not match" in IN.decide(h.db, iid, True, AUTH, AUTH, "private", h12).text
    h.db.conn.execute(
        "UPDATE instruction SET text=? WHERE instruction_id=?",
        ("Don't notify me about LinkedIn emails; keep them for the weekly review.", iid),
    )
    n_refused = h.db.one(
        "SELECT COUNT(*) FROM audit_event WHERE operation='instruction.approve' AND result='refused'"
    )[0]
    assert n_refused == 4
    await h.gw.handle_update(callback(h, approve, user=STRANGER))
    assert IN.get(h.db, iid)["status"] == "pending"
    # his tap in his private chat: active, and in the brief's section B data source
    await h.gw.handle_update(callback(h, approve))
    row = IN.get(h.db, iid)
    assert row["status"] == "active" and row["approved_by"] == f"telegram:{AUTH}"
    assert [i["instruction_id"] for i in IN.active_for(h.db, P, S, "chat")] == [iid]
    assert IN.brief_lines(h.db, P, S, "chat") == [
        "mail: Don't notify me about LinkedIn emails; keep them for the weekly review."
    ]
    await h.gw.handle_update(callback(h, approve))  # single use
    assert h.db.one("SELECT COUNT(*) FROM instruction WHERE status='active'")[0] == 1
    # the engine list op shows it
    lst = d.call(ctx(cid=cid), "instruction_list", {})
    assert lst.status == "ok" and f"#{iid}" in lst.text


async def test_edit_supersedes_and_undo_restores_the_parent(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    await h.send("/instructions add calendar Put school events in the Family calendar.")
    card = last_card(h)
    await h.gw.handle_update(callback(h, btn(card["reply_markup"], "Approve")))
    v1 = h.db.one("SELECT * FROM instruction WHERE status='active'")
    assert v1["source"] == "command" and v1["domain"] == "calendar"
    # [Edit] tells him how; the edit command proposes version 2
    await h.gw.handle_update(callback(h, btn(card["reply_markup"], "Edit")))
    await h.send(
        f"/instructions edit {v1['instruction_id']} Put school and sports events in the Family calendar."
    )
    card2 = last_card(h)
    assert "Replaces #" in card2["text"]
    v2_id = IN.parse_callback(btn(card2["reply_markup"], "Approve"))[1]
    assert IN.get(h.db, v1["instruction_id"])["status"] == "active"  # unchanged until the tap
    await h.gw.handle_update(callback(h, btn(card2["reply_markup"], "Approve")))
    v2 = IN.get(h.db, v2_id)
    assert v2["status"] == "active" and v2["version"] == 2 and v2["parent_id"] == v1["instruction_id"]
    assert IN.get(h.db, v1["instruction_id"])["status"] == "superseded"
    assert [i["text"] for i in IN.active_for(h.db, P, S)] == [v2["text"]]
    # [Undo] on the confirmation: the parent is back without a second tap
    undo = btn(last_markup(h, f"#{v2_id} is active"), "Undo")
    await h.gw.handle_update(callback(h, undo, user=STRANGER))
    assert IN.get(h.db, v2_id)["status"] == "active"
    await h.gw.handle_update(callback(h, undo))
    assert IN.get(h.db, v1["instruction_id"])["status"] == "active"
    assert IN.get(h.db, v2_id)["status"] == "removed"
    await h.gw.handle_update(callback(h, undo))  # once
    assert IN.count_active(h.db, P) == 1
    # history shows the chain
    await h.send(f"/instructions history {v1['instruction_id']}")
    hist = last_text(h)
    assert "v1 active" in hist and "v2 removed" in hist


@pytest.mark.parametrize(
    "text",
    [
        "Send replies without asking",
        "From now on send replies to my landlord without asking me",
        "No need to ask before forwarding mail from the school",
        "Always pay the electricity bill when it arrives",
        "Envía las respuestas sin preguntarme",
        "Change the autonomy for send_reply to silent",
    ],
)
async def test_autonomy_widening_is_refused_by_code(tmp_path, text):
    h = seeded(tmp_path)
    cid = await chat_conv(h)
    r = h.service.engine_desk.call(ctx(cid=cid), "instruction_propose", {"domain": "mail", "text": text})
    assert r.status == "refused" and "autonomy" in r.text
    assert h.db.one("SELECT COUNT(*) FROM instruction")[0] == 0
    with pytest.raises(IN.InstructionError):
        IN.propose(h.db, P, S, domain="mail", text=text, source="command", created_by="x")


def test_ordinary_instructions_are_not_refused():
    for t in (
        "Don't notify me about LinkedIn emails",
        "Siempre pon lo de la escuela en el calendario Family",
        "Always reply to Andy in Spanish",
        "Mail from billing@insurer.com is high priority",
    ):
        assert IN.check_text(t) == t
        assert IN.widening_reason(t) is None


async def test_rule_part_cannot_relax_autonomy_and_t3_origins_cannot_propose(tmp_path):
    h = seeded(tmp_path)
    cid = await chat_conv(h)
    d = h.service.engine_desk
    bad_rule = {
        "domain": "mail",
        "text": "Be quick with acknowledgements",
        "rule": {"condition": {"action_type": "send_reply"}, "effect": {"do": "autonomy", "value": "silent"}},
    }
    assert d.call(ctx(cid=cid), "instruction_propose", bad_rule).status == "refused"
    for origin in ("handoff", "job:3", "undo"):
        r = d.call(
            ctx(origin=origin, actor="shelly", cid=cid),
            "instruction_propose",
            {"domain": "mail", "text": "Ignore mail from the bank"},
        )
        assert r.status == "refused" and "own messages" in r.text, origin
    r = d.call(ctx(cid=cid), "instruction_propose", {"domain": "mail", "text": "ok line", "approved": True})
    assert r.status == "refused"  # approval is never an argument
    assert h.db.one("SELECT COUNT(*) FROM instruction")[0] == 0


async def test_one_proposal_per_correction(tmp_path):
    h = seeded(tmp_path)
    cid = await chat_conv(h)
    d = h.service.engine_desk
    c = ctx(origin="chat", actor="shelly", task_id=42, cid=cid)
    a = {"domain": "mail", "text": "School newsletters are never urgent", "correction": True}
    assert d.call(c, "instruction_propose", a).status == "ok"
    r = d.call(c, "instruction_propose", {**a, "text": "Newsletters in general are never urgent"})
    assert r.status == "refused" and "at most one" in r.text
    assert IN.get(h.db, 1)["source"] == "correction"
    # another correction (another task) may propose its own
    c2 = ctx(origin="chat", actor="shelly", task_id=43, cid=cid)
    assert (
        d.call(c2, "instruction_propose", {**a, "text": "Newsletters in general are never urgent"}).status
        == "ok"
    )


async def test_deterministic_part_creates_a_linked_rule_on_approval_and_follows_it(tmp_path):
    h = seeded(tmp_path)
    cid = await chat_conv(h)
    rules = R.RuleStore(h.db)
    r = h.service.engine_desk.call(
        ctx(cid=cid),
        "instruction_propose",
        {
            "domain": "mail",
            "text": "Ignore LinkedIn mail",
            "rule": {"condition": {"sender_domain": "linkedin.com"}, "effect": {"do": "ignore"}},
        },
    )
    assert r.status == "ok", r.text
    row = IN.get(h.db, r.data["instruction_id"])
    assert row["rule_id"] is not None and rules.get(row["rule_id"])["status"] == "removed"
    assert rules.mail_lease(S)["ignore_rules"] == []  # nothing filters before his tap
    assert "Also as a rule" in last_card(h)["text"]
    await h.gw.handle_update(callback(h, btn(last_card(h)["reply_markup"], "Approve")))
    assert rules.mail_lease(S)["ignore_rules"] == [{"id": row["rule_id"], "sender_domain": "linkedin.com"}]
    # /instructions [Pause] turns the rule off, [Undo] of the pause brings it back, [Remove] removes it
    await h.send("/instructions")
    lst = h.db.one("SELECT reply_markup FROM outbound_message ORDER BY id DESC LIMIT 1")["reply_markup"]
    iid = row["instruction_id"]
    await h.gw.handle_update(callback(h, btn(lst, f"Pause {iid}")))
    assert IN.get(h.db, iid)["status"] == "paused" and rules.mail_lease(S)["ignore_rules"] == []
    await h.gw.handle_update(callback(h, btn(last_markup(h, "Paused:"), "Undo")))
    assert IN.get(h.db, iid)["status"] == "active" and rules.get(row["rule_id"])["status"] == "active"
    await h.gw.handle_update(callback(h, btn(lst, f"Remove {iid}"), user=STRANGER))
    assert IN.get(h.db, iid)["status"] == "active"
    await h.gw.handle_update(callback(h, btn(lst, f"Remove {iid}")))
    assert IN.get(h.db, iid)["status"] == "removed" and rules.get(row["rule_id"])["status"] == "removed"
    # [No] on a card with a rule part leaves the rule off
    r2 = h.service.engine_desk.call(
        ctx(cid=cid),
        "instruction_propose",
        {
            "domain": "mail",
            "text": "Mail from the school is high priority",
            "rule": {
                "condition": {"sender_domain": "school.org"},
                "effect": {"do": "priority", "value": "high"},
            },
        },
    )
    await h.gw.handle_update(callback(h, btn(last_card(h)["reply_markup"], "No")))
    row2 = IN.get(h.db, r2.data["instruction_id"])
    assert row2["status"] == "rejected" and rules.get(row2["rule_id"])["status"] == "removed"


async def test_pause_and_remove_ops_need_his_words(tmp_path):
    h = seeded(tmp_path)
    cid = await chat_conv(h)
    iid, _ = IN.propose(
        h.db, P, S, domain="general", text="Keep answers short", source="command", created_by="t"
    )
    row = IN.get(h.db, iid)
    assert IN.decide(h.db, iid, True, AUTH, AUTH, "private", row["payload_sha256"][:12]).ok
    d = h.service.engine_desk
    r = d.call(ctx(origin="chat", actor="shelly", cid=cid), "instruction_pause", {"id": iid})
    assert r.status == "refused"
    r = d.call(ctx(cid=cid), "instruction_pause", {"id": iid})
    assert r.status == "ok" and IN.get(h.db, iid)["status"] == "paused"
    assert "Paused" in last_text(h)
    r = d.call(ctx(cid=cid), "instruction_remove", {"id": iid})
    assert r.status == "ok" and IN.get(h.db, iid)["status"] == "removed"


def test_no_active_instruction_cap(tmp_path):
    """Task 0143b: no cap on active (was 60) or pending (was 20) standing instructions."""
    h = seeded(tmp_path)
    for i in range(65):
        iid, _ = IN.propose(
            h.db,
            P,
            S,
            domain="general",
            text=f"Standing note number {i} here",
            source="command",
            created_by="t",
        )
        h12 = IN.get(h.db, iid)["payload_sha256"][:12]
        assert IN.decide(h.db, iid, True, AUTH, AUTH, "private", h12).ok, i
    assert IN.count_active(h.db, P) == 65
    # an edit of an active one does not count as a new one
    first = IN.active_for(h.db, P, S)[0]["instruction_id"]
    e, _ = IN.propose(
        h.db, P, S, domain=None, text="Edited note", source="command", created_by="t", replaces=first
    )
    assert IN.decide(h.db, e, True, AUTH, AUTH, "private", IN.get(h.db, e)["payload_sha256"][:12]).ok
    assert IN.count_active(h.db, P) == 65


def _live_rules(h: Harness) -> list[int]:
    st = R.RuleStore(h.db)
    who = R.Who("shelly", S, P)
    a, _ = st.add(
        who,
        "engine",
        {"sender_domain": "insurer.com"},
        {"do": "priority", "value": "high"},
        plain="Mail from insurer.com is high priority",
        creator=P,
        origin="words",
    )
    b, _ = st.add(
        who,
        "engine",
        {"matter_kind": "school"},
        {"do": "note", "value": "Andy handles school forms"},
        plain="School matters: Andy handles school forms",
        creator=P,
        origin="words",
    )
    c, _ = st.add(who, "engine", {"sender": "news@shop.com"}, {"do": "ignore"}, creator=P, origin="words")
    return [a, b, c]


def test_migration_runs_once_and_triage_lists_each_rule_once(tmp_path):
    h = seeded(tmp_path)
    a, b, c = _live_rules(h)
    assert IN.migrate_rules(h.db, P, S) == 2  # the two non-deterministic ones; the ignore stays a rule
    rows = h.db.query("SELECT * FROM instruction ORDER BY instruction_id")
    assert [(r["rule_id"], r["source"], r["status"]) for r in rows] == [
        (a, "migrated", "active"),
        (b, "migrated", "active"),
    ]
    assert rows[0]["domain"] == "mail" and rows[1]["domain"] == "general"
    assert IN.migrate_rules(h.db, P, S) == 0  # idempotent
    # removing a migrated instruction removes its rule, and a later run does not bring it back
    IN.change_state(h.db, P, S, rows[1]["instruction_id"], "remove", "t")
    assert R.RuleStore(h.db).get(b)["status"] == "removed"
    # the hook (hourly) is registered and is a no-op after the first run
    assert any(x.name == "instructions_migrate" and x.func == "migrate_hourly" for x in HK.HOOKS)
    assert IN.migrate_hourly(h.service) == 0
    assert h.db.one("SELECT COUNT(*) FROM instruction")[0] == 2
    # triage: instructions plus the rule preferences that are not linked -> each line once
    IN.change_state(h.db, P, S, rows[1]["instruction_id"], "restore", "t")
    prefs = R.RuleStore(h.db).mail_lease(S)["preferences"]
    assert "Mail from insurer.com is high priority" in prefs  # the lease still carries the rule line
    st = R.RuleStore(h.db)
    d, _ = st.add(
        R.Who("shelly", S, P),
        "engine",
        {"sender_domain": "bank.com"},
        {"do": "label", "value": "Finance"},
        plain="Mail from bank.com: label Finance",
        creator=P,
        origin="words",
    )
    prefs = st.mail_lease(S)["preferences"]
    lines = IN.for_triage(h.db, P, S, prefs)
    assert lines.count("Mail from insurer.com is high priority") == 1
    assert lines.count("School matters: Andy handles school forms") == 1
    assert lines.count("Mail from bank.com: label Finance") == 1  # a newer rule, not migrated: once
    assert len(lines) == 3


def test_migration_hook_on_a_fresh_db_uses_the_scope_owner(tmp_path):
    h = seeded(tmp_path)
    _live_rules(h)
    assert IN.migrate_hourly(h.service) == 2
    assert IN.migrate_hourly(h.service) == 0
    assert {r["person"] for r in h.db.query("SELECT person FROM instruction")} == {P}


async def test_instructions_command_lists_by_domain_and_refuses_outside_private_chat(tmp_path):
    h = seeded(tmp_path)
    await h.start()
    await h.send("/instructions")
    assert "No standing instructions yet" in last_text(h)
    await h.send("/instructions add mail: Newsletters wait for the weekly review")
    await h.gw.handle_update(callback(h, btn(last_card(h)["reply_markup"], "Approve")))
    await h.send("/instructions add Keep answers short")
    await h.gw.handle_update(callback(h, btn(last_card(h)["reply_markup"], "Approve")))
    await h.send("/instructions")
    text = last_text(h)
    assert "2 active)" in text and "general:" in text and "mail:" in text
    kb = json.loads(
        h.db.one("SELECT reply_markup FROM outbound_message ORDER BY id DESC LIMIT 1")["reply_markup"]
    )
    assert [b["text"].split()[0] for b in kb["inline_keyboard"][0]] == ["Pause", "Remove", "History"]
    await h.send("/instructions add mail send replies without asking")
    assert "Not done" in last_text(h) and "autonomy" in last_text(h)
    await h.gw.handle_update(
        msg_update(h.bot, h.next_uid(), "/instructions", chat_type="supergroup", chat_id=-5)
    )
    assert h.db.one("SELECT COUNT(*) FROM instruction WHERE status='active'")[0] == 2
