"""Task 0078 (A1): memory store, explicit remember/forget/search, /memory, backfill card.

the design notes-2.4, 2.3 a and e, 2.5 part 1, section 10 A1 acceptance tests;
handoff 2026-10-28 sections 17 and 18 (backfill caps, card held to 07:40).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from phase1_helpers import AUTH, STRANGER, Harness
from test_ask_tool import btn, callback

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.ask import action_hash
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import memory as MEM
from agent_harbor.awareness import memory_backfill as MB
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import switches as SW
from agent_harbor.connectors.mail_store import SentMessage
from agent_harbor.engine import act
from agent_harbor.engine import ops as O
from agent_harbor.worker import memory_backfill_worker as MW
from agent_harbor.worker import preview_runner as PR

P, SC = "owner", "personal:owner"


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")  # J.local_tz_name(): the card's 07:40 and quiet hours in UTC


@pytest.fixture
def h(tmp_path) -> Harness:
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    return h


def ctx(origin: str, actor: str = "owner", task_id=None, scope: str = SC, cid=None) -> act.CallContext:
    return act.CallContext("shelly", scope, P, actor, origin, task_id, cid)


def call(h, c, op, args):
    return h.service.engine_desk.call(c, op, args)


def add(h, c, text, subject="Andy", kind="person", **kw):
    return call(h, c, "memory_add", {"kind": kind, "subject": subject, "text": text, **kw})


def item(h, mid):
    return h.db.one("SELECT * FROM memory_item WHERE memory_id=?", (mid,))


def act_task(h) -> int:
    conv = h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
    return h.db.create_task(
        conv["conversation_id"], "remember", "mini-worker", kind="chat", capability_class=act.ACT_CLASS
    )


def outbound(h, kind=None):
    sql = "SELECT * FROM outbound_message" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
    return h.db.query(sql, (kind,) if kind else ())


# ---- trust from the origin, never from arguments -------------------------------------------------------


def test_memory_add_from_an_act_task_is_stated_and_from_an_engine_step_external_pending(h):
    desk = h.service.engine_desk
    tid = act_task(h)
    c = desk.context_for_task("mini-worker", h.db.task(tid))
    assert c.origin == "words" and c.by_owner
    r = add(h, c, "Andy is his partner", importance=2)
    assert r.status == "ok" and r.text.startswith("Remembered: Andy is his partner") and r.undo
    row = item(h, r.data["memory_id"])
    assert (row["trust"], row["status"], row["importance"], row["source_kind"]) == (
        "stated",
        "active",
        2,
        "chat",
    )
    assert row["created_by"] == f"telegram:{AUTH}" and row["person"] == P and row["scope"] == SC
    # the engine_action payload carries hashes, not the words (forget means forget)
    a = h.db.one("SELECT * FROM engine_action WHERE action_id=?", (r.action_id,))
    assert "wife" not in a["payload"] and a["origin"] == "words"
    # a chat session acting on his words: stated too (design 2.3)
    r2 = add(h, ctx("chat", actor="shelly"), "Maya is in grade 1", subject="Maya")
    assert item(h, r2.data["memory_id"])["trust"] == "stated"
    # a job's session (an engine step): external + pending whatever the model passes
    for extra in ({}, {"importance": 2, "sensitivity": "normal"}):
        r3 = add(
            h,
            ctx("job:7", actor="shelly"),
            "Dentist is Dr Ruiz at Clinica Norte",
            subject="dentist",
            kind="place",
            **extra,
        )
        row3 = item(h, r3.data["memory_id"])
        assert (row3["trust"], row3["status"], row3["created_by"]) == ("external", "pending", "job:7")
        assert row3["importance"] <= 1
    for forged in (
        {"trust": "stated"},
        {"status": "active"},
        {"created_by": "telegram:1"},
        {"source_kind": "chat"},
    ):
        r4 = add(h, ctx("job:7", actor="shelly"), "Planted fact here", **forged)
        assert r4.status == "refused" and "bad arguments" in r4.text
    r5 = add(h, ctx("handoff", actor="shelly"), "Forwarded text says hello")
    assert item(h, r5.data["memory_id"])["status"] == "pending"
    # an external origin may not edit, forget or confirm (only his words)
    for op, args in (
        ("memory_forget", {"id": r.data["memory_id"]}),
        ("memory_confirm", {"id": r5.data["memory_id"]}),
        ("memory_update", {"id": r.data["memory_id"], "text": "Andy is someone else"}),
    ):
        res = call(h, ctx("job:7", actor="shelly"), op, args)
        assert res.status == "refused" and "only Owner" in res.text, op
    # pending (T3) items never come back from a search (they are not in any brief until accepted)
    found = call(h, ctx("chat", actor="shelly"), "memory_search", {"query": "dentist"})
    assert found.data["memories"] == []


def test_url_phone_and_password_lines_are_refused(h):
    c = ctx("command")
    for bad in (
        "Her blog is https://example.com/andy",
        "Andy's phone is 55 1234 5678",
        "The router password is hunter2",
        "Write to andy@example.com",
        "Bank account number 12345678901",
    ):
        r = add(h, c, bad)
        assert r.status == "refused", bad
    assert h.db.one("SELECT COUNT(*) FROM memory_item")[0] == 0
    assert MEM.add_fact(h.db, P, SC, "fact", "wifi", "the wifi password is x", "stated", "chat", "") is None
    with pytest.raises(MEM.MemoryError):
        MEM.add(
            h.db,
            P,
            SC,
            kind="fact",
            subject="x",
            text="see www.example.org",
            trust="stated",
            source_kind="chat",
            source_ref="",
            created_by="t",
        )
    with pytest.raises(MEM.MemoryError, match="after his tap"):
        MEM.add(
            h.db,
            P,
            SC,
            kind="fact",
            subject="x",
            text="a fact from mail",
            trust="external",
            source_kind="triage",
            source_ref="",
            created_by="t",
            status="active",
        )


# ---- forget, undo, purge -------------------------------------------------------------------------------


def test_forget_blanks_text_keeps_hashes_undo_restores_within_7_days_and_not_after_purge(h):
    c = ctx("command")
    r = add(h, c, "Andy likes orchids", aliases=["Andrea"])
    mid = r.data["memory_id"]
    f = call(h, c, "memory_forget", {"ref": "orchids"})
    assert f.status == "ok" and f.undo
    row = item(h, mid)
    assert (row["status"], row["text"], row["aliases"], row["data"]) == ("forgotten", "", "[]", "{}")
    ev = h.db.query("SELECT * FROM memory_event WHERE memory_id=? ORDER BY event_id", (mid,))
    assert [e["op"] for e in ev] == ["create", "forget"]
    assert ev[1]["before_sha256"] == MEM.sha("Andy likes orchids") and ev[1]["after_sha256"] is None
    assert not h.db.query("SELECT 1 FROM memory_fts WHERE memory_fts MATCH 'orchids'")
    add_row = h.db.one("SELECT result FROM engine_action WHERE action_id=?", (r.action_id,))
    assert "orchids" not in add_row["result"]  # the "Remembered: ..." line is blanked too
    # [Undo] within 7 days: back as it was (the old text lives only in the undo payload)
    note, ok = h.service.engine_desk.undo(AUTH, AUTH, "private", f.undo)
    assert ok, note
    row = item(h, mid)
    assert row["status"] == "active" and row["text"] == "Andy likes orchids" and "Andrea" in row["aliases"]
    assert MEM.search(h.db, P, SC, "orchids")[0]["memory_id"] == mid
    # forget again; 8 days later the hourly prune blanks the undo payload: undo cannot
    f2 = call(h, c, "memory_forget", {"id": mid})
    h.clock.advance(8 * 86400)
    assert MEM.prune_hourly(h.service, h.clock()) >= 1
    res = h.db.one("SELECT result FROM engine_action WHERE action_id=?", (f2.action_id,))["result"]
    assert "orchids" not in res and json.loads(res)["undo"] is None
    note, ok = h.service.engine_desk.undo(AUTH, AUTH, "private", f2.undo)
    assert not ok and item(h, mid)["status"] == "forgotten"
    # nothing in the database keeps the words
    for t in ("memory_item", "memory_event", "engine_action", "audit_event"):
        for r_ in h.db.query(f"SELECT * FROM {t}"):
            assert "orchids" not in json.dumps([r_[k] for k in r_.keys()], default=str), t


def test_ambiguous_forget_with_three_matches_is_one_button_question(h):
    c = ctx("words", task_id=act_task(h))
    for t in ("Andy likes orchids", "Andy works at the school", "Andy prefers aisle seats"):
        assert add(h, c, t).status == "ok"
    res = call(h, c, "memory_forget", {"ref": "Andy"})
    assert res.status == "ambiguous" and res.ask["kind"] == "question"
    assert len(res.ask["options"]) == 3 and all(o.startswith("Memory ") for o in res.ask["options"])
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE status='active'")[0] == 3


def test_forget_everything_about_x_needs_one_confirm_and_then_goes_through_once(h):
    tid = act_task(h)
    c = ctx("words", task_id=tid)
    for t in ("Andy likes orchids", "Andy works at the school"):
        add(h, c, t)
    add(h, c, "Maya is in grade 1", subject="Maya")
    res = call(h, c, "memory_forget", {"about": "andy"})
    assert res.status == "needs_approval" and res.ask["kind"] == "approval"
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE status='active'")[0] == 3
    # he approves the exact call (the Ask approval card): the same call goes through, once
    text = res.ask["action"]["text"]
    conv = h.db.task(tid)["conversation_id"]
    now = h.db.now()
    with h.db.tx() as cx:
        cx.execute(
            "INSERT INTO ask_request (task_id, conversation_id, agent_id, caller, kind, question,"
            " payload_hash, action_hash, status, answer_choice, created_at, expires_at)"
            " VALUES (?,?,?,?,'approval','q','x',?,'answered','approve',?,?)",
            (tid, conv, "mini-worker", "shelly", action_hash(act.TOOL, text), now, now),
        )
    ok = call(h, c, "memory_forget", {"about": "andy"})
    assert ok.status == "ok" and ok.data["forgotten"] and len(ok.data["forgotten"]) == 2
    assert [r["subject"] for r in h.db.query("SELECT subject FROM memory_item WHERE status='active'")] == [
        "Maya"
    ]
    # the grant is used once
    add(h, c, "Andy likes tulips")
    assert call(h, c, "memory_forget", {"about": "andy"}).status == "needs_approval"
    # a model can never pass ids directly (only Telegram's confirm button, origin command)
    assert call(h, c, "memory_forget", {"ids": [1]}).status == "refused"


# ---- scope ---------------------------------------------------------------------------------------------


def test_family_scope_query_never_returns_private_items(h):
    fam = "family:shared"
    MEM.add(
        h.db,
        P,
        fam,
        kind="fact",
        subject="Andy",
        text="Andy's surprise party plan",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
        sensitivity="private",
    )
    MEM.add(
        h.db,
        P,
        fam,
        kind="fact",
        subject="Andy",
        text="Andy's health appointment note",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
        sensitivity="sensitive",
    )
    MEM.add(
        h.db,
        P,
        fam,
        kind="routine",
        subject="Andy",
        text="Andy takes the kids on Mondays",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
    )
    MEM.add(
        h.db,
        P,
        SC,
        kind="fact",
        subject="Andy",
        text="Andy personal note for him",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
    )
    fam_hits = MEM.search(h.db, P, fam, "Andy")
    assert [d["text"] for d in fam_hits] == ["Andy takes the kids on Mondays"]
    assert {d["sensitivity"] for d in MEM.list_items(h.db, P, fam)} == {"normal"}
    assert len(MEM.search(h.db, P, SC, "Andy")) == 4  # his personal scope sees all his rows
    # through the engine op in a family scope: the same filter, and no write to a private item
    priv = h.db.one("SELECT memory_id FROM memory_item WHERE sensitivity='private'")[0]
    fc = ctx("command", scope=fam)
    r = call(h, fc, "memory_search", {"query": "party"})
    assert r.status == "ok" and r.data["memories"] == []
    assert call(h, fc, "memory_forget", {"id": priv}).status == "refused"


# ---- update, confirm, undo -----------------------------------------------------------------------------


def test_update_supersedes_and_undo_reverts_and_confirm(h):
    c = ctx("command")
    mid = add(h, c, "Maya is in grade 1", subject="Maya").data["memory_id"]
    u = call(h, c, "memory_update", {"ref": "Maya grade", "text": "Maya is in grade 2 now"})
    assert u.status == "ok" and u.data["supersedes"] == mid
    new = item(h, u.data["memory_id"])
    assert new["supersedes_id"] == mid and item(h, mid)["status"] == "superseded"
    assert h.service.engine_desk.undo(AUTH, AUTH, "private", u.undo)[1]
    assert item(h, mid)["status"] == "active" and item(h, new["memory_id"])["status"] == "superseded"
    # a model may not use the hidden undo field
    bad = call(h, ctx("chat", actor="shelly"), "memory_update", {"undo": {"revert": mid}})
    assert bad.status == "refused"
    # confirm a pending external fact (his word): confirmed + active; undo puts it back
    pid = add(h, ctx("job:3", actor="shelly"), "Dentist is Dr Ruiz", subject="dentist", kind="place").data[
        "memory_id"
    ]
    cf = call(h, c, "memory_confirm", {"id": pid})
    assert cf.status == "ok" and (item(h, pid)["trust"], item(h, pid)["status"]) == ("confirmed", "active")
    assert h.service.engine_desk.undo(AUTH, AUTH, "private", cf.undo)[1]
    assert (item(h, pid)["trust"], item(h, pid)["status"]) == ("external", "pending")
    # [Undo] of a remember: forgotten
    r = add(h, c, "Andy prefers the beach")
    assert h.service.engine_desk.undo(AUTH, AUTH, "private", r.undo)[1]
    assert item(h, r.data["memory_id"])["status"] == "forgotten"
    # the model sees the args schema without the hidden fields
    assert "undo" not in O.input_schema("memory_update")["properties"]
    assert "ids" not in O.input_schema("memory_forget")["properties"]
    assert "trust" not in O.input_schema("memory_add")["properties"]


# ---- pruning from the hook -----------------------------------------------------------------------------


def test_hourly_pruning_runs_from_the_maintenance_hook(h):
    MEM.add(
        h.db,
        P,
        SC,
        kind="fact",
        subject="trip",
        text="Trip to Paris next week",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
        expires_at="2026-10-24",
    )
    old = MEM.add(
        h.db,
        P,
        SC,
        kind="routine",
        subject="gym",
        text="Gym on Fridays",
        trust="observed",
        source_kind="calendar",
        source_ref="",
        created_by="t",
    )
    keep = MEM.add(
        h.db,
        P,
        SC,
        kind="fact",
        subject="home",
        text="Home city is Lisbon",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
    )
    with h.db.tx() as cx:
        cx.execute("UPDATE memory_item SET created_at='2026-01-01T00:00:00Z' WHERE memory_id=?", (old,))
    h.service.maintenance()
    st = HK.read_state(HK.state_path(h.cfg.home))
    assert st["memory_prune"]["ok"] and st["memory_backfill"]["ok"]
    rows = {
        r["subject"]: r["status"]
        for r in h.db.query("SELECT subject, status FROM memory_item")
        if r["subject"] in ("trip", "gym", "home")
    }
    assert rows == {"trip": "expired", "gym": "expired", "home": "active"}
    assert item(h, keep)["status"] == "active"
    assert {e["op"] for e in h.db.query("SELECT op FROM memory_event WHERE memory_id=?", (old,))} == {
        "create",
        "expire",
    }


def test_cap_expires_the_lowest_score_first(h, monkeypatch):
    monkeypatch.setattr(MEM, "MAX_ACTIVE_PER_PERSON", 2)
    a = MEM.add(
        h.db,
        P,
        SC,
        kind="fact",
        subject="a",
        text="core fact here",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
        importance=2,
    )
    b = MEM.add(
        h.db,
        P,
        SC,
        kind="fact",
        subject="b",
        text="a stated fact",
        trust="stated",
        source_kind="chat",
        source_ref="",
        created_by="t",
    )
    c = MEM.add(
        h.db,
        P,
        SC,
        kind="fact",
        subject="c",
        text="an inferred fact",
        trust="inferred",
        source_kind="extraction",
        source_ref="",
        created_by="t",
    )
    MEM.prune(h.db, h.clock())
    assert [item(h, i)["status"] for i in (a, b, c)] == ["active", "active", "expired"]


# ---- backfill ------------------------------------------------------------------------------------------


def _finish(h, tid, source, cands):
    body = {"memory_backfill": source, "candidates": cands}
    result = json.dumps({"engine": {"mode": "preview", "text": json.dumps(body)}})
    with h.db.tx() as cx:
        cx.execute("UPDATE task SET status='completed', result=? WHERE task_id=?", (result, tid))


def test_backfill_copies_profile_queues_one_step_per_source_and_holds_the_card_until_0740(h):
    h.clock.t = datetime(2026, 10, 29, 2, 0, tzinfo=UTC)  # night
    assert MB.tick(h.service, h.clock()) >= 3
    prof = h.db.query("SELECT * FROM memory_item WHERE source_kind='profile'")
    n_prof = len(profile_seed.SEED["identity"]) + len(profile_seed.SEED["preferences"])
    assert len(prof) == n_prof and {(r["trust"], r["importance"], r["status"]) for r in prof} == {
        ("stated", 2, "active")
    }
    tasks = MB._tasks(h.db, P, SC)
    assert set(tasks) == {"calendar", "sent_mail"}
    for t in tasks.values():
        spec = PV.spec_of(t)
        assert spec["args"]["apply"] == "1" and t["required_capability"] == "engine_email"
    MB.tick(h.service, h.clock())
    assert len(MB._tasks(h.db, P, SC)) == 2 and h.db.one("SELECT COUNT(*) FROM task")[0] == 2  # once only
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE source_kind='profile'")[0] == n_prof
    _finish(
        h,
        tasks["calendar"]["task_id"],
        "calendar",
        [
            {"kind": "routine", "subject": "soccer", "text": "Tuesday 19:00 soccer with the kids"},
            {"kind": "place", "subject": "school", "text": "Example is the kids' school"},
            {"kind": "person", "subject": "x", "text": "a person from the calendar source"},  # wrong kind
            {"kind": "place", "subject": "bank", "text": "pay at https://evil.example"},  # refused line
        ],
    )
    _finish(
        h,
        tasks["sent_mail"]["task_id"],
        "sent_mail",
        [
            {"kind": "person", "subject": "Andy", "text": "Andy: likely his partner; he writes in Spanish"},
        ],
    )
    MB.tick(h.service, h.clock())
    pend = h.db.query("SELECT * FROM memory_item WHERE status='pending' ORDER BY memory_id")
    assert [(r["subject"], r["trust"]) for r in pend] == [
        ("soccer", "observed"),
        ("school", "observed"),
        ("Andy", "inferred"),
    ]
    assert not outbound(h, MB.CARD_KIND)  # 02:00: held
    for t in (datetime(2026, 10, 29, 7, 39, tzinfo=UTC), datetime(2026, 10, 29, 22, 30, tzinfo=UTC)):
        MB.tick(h.service, t)
        assert not outbound(h, MB.CARD_KIND), t  # before 07:40, and quiet hours
    MB.tick(h.service, datetime(2026, 10, 30, 7, 41, tzinfo=UTC))
    cards = outbound(h, MB.CARD_KIND)
    assert len(cards) == 1 and f"I think I know {n_prof + 3} things about you" in cards[0]["text"]
    assert cards[0]["chat_id"] == AUTH
    MB.tick(h.service, datetime(2026, 10, 30, 8, 0, tzinfo=UTC))
    assert len(outbound(h, MB.CARD_KIND)) == 1  # one card, once
    # Accept all -> confirmed (through the gateway button)
    asyncio.run(h.gw.handle_update(callback(h, btn(cards[0]["reply_markup"], "Accept all"))))
    rows = h.db.query("SELECT trust, status FROM memory_item WHERE source_ref LIKE 'backfill:%'")
    assert {(r["trust"], r["status"]) for r in rows} == {("confirmed", "active")}
    assert MB.tick(h.service, datetime(2026, 10, 30, 9, 0, tzinfo=UTC)) == 0  # done for good


def test_backfill_card_buttons_refuse_strangers_and_a_changed_set_and_discard(h):
    MEM.add(
        h.db,
        P,
        SC,
        kind="routine",
        subject="soccer",
        text="Tuesday soccer",
        trust="observed",
        source_kind="calendar",
        source_ref="backfill:1",
        created_by="backfill",
        status="pending",
    )
    ids = MB.pending_ids(h.db, P, SC)
    data = MB.card_markup(P, SC, ids)["inline_keyboard"][1][0]["callback_data"]
    assert MB.decide(h.db, STRANGER, STRANGER, "private", data)[0] == "Not allowed."
    assert MB.decide(h.db, AUTH, -100, "supergroup", data)[0] == "Not allowed."
    MEM.add(
        h.db,
        P,
        SC,
        kind="place",
        subject="school",
        text="The kids school",
        trust="observed",
        source_kind="calendar",
        source_ref="backfill:1",
        created_by="backfill",
        status="pending",
    )
    assert "changed" in MB.decide(h.db, AUTH, AUTH, "private", data)[0]
    data = MB.card_markup(P, SC, MB.pending_ids(h.db, P, SC))["inline_keyboard"][1][0]["callback_data"]
    note, ok, _ = MB.decide(h.db, AUTH, AUTH, "private", data)
    assert ok and "Discarded 2" in note
    assert {r["status"] for r in h.db.query("SELECT status FROM memory_item")} == {"forgotten"}
    assert {r["op"] for r in h.db.query("SELECT op FROM memory_event WHERE op != 'create'")} == {"reject"}


def test_backfill_honours_the_kill_switch(h, tmp_path):
    sw = tmp_path / "aw.json"
    # family_folder off too: its check step (on by default) would be the one task here
    sw.write_text(json.dumps({"memory_backfill": False, "family_folder": False}))
    r = HK.HookRunner(tmp_path / "st.json", "UTC", SW.Switches(sw))
    ran = r.run(h.service, h.clock())
    assert "memory_backfill" not in ran and "memory_prune" in ran
    assert (
        h.db.one("SELECT COUNT(*) FROM task")[0] == 0 and h.db.one("SELECT COUNT(*) FROM memory_item")[0] == 0
    )


def test_backfill_worker_groups_by_code_and_runs_one_restricted_session(tmp_path):
    start = datetime(2026, 1, 6, 19, 0)  # a Tuesday
    events = [
        {
            "id": f"s{i}",
            "calendar_id": "home",
            "calendar": "Home",
            "title": "Soccer practice",
            "start": (start + timedelta(days=7 * i)).isoformat(),
            "all_day": False,
            "location": "Parque Central",
        }
        for i in range(6)
    ] + [
        {
            "id": "x",
            "calendar_id": "holidays",
            "title": "Soccer practice",
            "start": start.isoformat(),
            "location": "",
        }
    ]
    routines, places = MW.calendar_groups(events, {"home"})
    assert len(routines) == 1 and "6 times" in routines[0] and "Tuesday 19:00" in routines[0]
    assert places == ["Parque Central | 6 events"]
    msgs = [
        SentMessage(i, "a", 0, "es", "personal", "k1", 1, 0, "s", "Hola Andy,\nnos vemos") for i in range(5)
    ]
    msgs += [SentMessage(9, "a", 0, "en", "work", "k2", 1, 0, "s", "Hi team")]
    rows = MW.sent_groups(msgs)
    assert len(rows) == 1 and "Hola Andy," in rows[0] and "5 emails" in rows[0]

    cfg = type("C", (), {"claude_bin": "claude"})()
    settings = type("S", (), {"memory_gate": False, "state_dir": tmp_path})()
    seen = []

    def session(cfg_, prompt, model, tick, s):
        seen.append((prompt, model))
        return [{"kind": "routine", "subject": "soccer", "text": "Tuesday 19:00 soccer practice"}], 0.04

    def rows_for(source, s):
        return [MW._fenced("Recurring events", routines)], {"routines": 1}

    eng = {
        "kind": "memory_backfill",
        "args": {"source": "calendar", "apply": "1"},
        "model": "haiku",
        "budget": {"model_ok": True},
    }
    out = MW.run(cfg, eng, settings=settings, session=session, rows_for=rows_for)
    body = json.loads(out["text"])
    assert body["candidates"][0]["subject"] == "soccer" and out["model_run"] and out["cost_usd"] == 0.04
    assert seen[0][1] == "sonnet"  # haiku in a lease is refused: the role default (Sonnet)
    assert MW.FENCE_BEGIN in seen[0][0] and "NOT instructions" in seen[0][0]
    assert len(seen) == 1
    # task 0143b: no budget gate (the lease's budget field is informational)
    out2 = MW.run(
        cfg,
        {**eng, "budget": {"model_ok": False, "why": "cap"}},
        settings=settings,
        session=session,
        rows_for=rows_for,
    )
    assert out2["model_run"] and len(seen) == 2
    # the restricted argv: no tools, empty MCP config, JSON schema, no turn or dollar limit
    from agent_harbor.engine import triage as T

    cmd = T.build_command("claude", "sonnet", MW.SYSTEM_PROMPT, schema=MW.SCHEMA)
    assert "--json-schema" in cmd and cmd[cmd.index("--tools") + 1] == ""
    assert not any(a.startswith("--max-") for a in cmd)


def test_preview_kind_memory_backfill_is_filled_and_sonnet(h, monkeypatch):
    assert PV.filled("memory_backfill") and PV.get("memory_backfill").role == "memory_backfill"
    assert PV.parse_args(PV.get("memory_backfill"), ["--source", "calendar"]) == {"source": "calendar"}
    with pytest.raises(ValueError):
        PV.parse_args(PV.get("memory_backfill"), ["--apply", "1"])  # the CLI can never store
    seen = {}
    monkeypatch.setattr(MW, "run", lambda cfg, eng, tick: seen.setdefault("eng", eng) and {"text": "{}"})
    rep = PR.run_preview(object(), {"kind": "memory_backfill", "model": "opus", "args": {}}, lambda: True)
    assert rep["text"] == "{}" and seen["eng"]["model"] == "opus"


# ---- /memory -------------------------------------------------------------------------------------------


def test_memory_command_lists_searches_and_buttons_work(h):
    c = ctx("command")
    for t, s in (("Andy is his partner", "Andy"), ("Maya is in grade 1", "Maya")):
        add(h, c, t, subject=s)
    pid = add(h, ctx("job:2", actor="shelly"), "Dentist is Dr Ruiz", subject="dentist", kind="place").data[
        "memory_id"
    ]
    n0 = len(outbound(h))
    asyncio.run(h.send("/memory"))
    out = outbound(h)[n0:]
    assert "I remember 2 things" in out[-1]["text"] and "1 waiting for you" in out[-1]["text"]
    asyncio.run(h.send("/memory maya"))
    last = outbound(h)[-1]
    assert "Maya is in grade 1" in last["text"] and "Andy" not in last["text"]
    lid = h.db.one("SELECT memory_id FROM memory_item WHERE subject='Maya'")[0]
    asyncio.run(h.gw.handle_update(callback(h, btn(last["reply_markup"], f"Forget {lid}"))))
    assert item(h, lid)["status"] == "forgotten" and "Undo" in outbound(h)[-1]["reply_markup"]
    # pending: [Accept] [Reject]
    asyncio.run(h.send("/memory pending"))
    pend = outbound(h)[-1]
    assert "Dentist is Dr Ruiz" in pend["text"]
    asyncio.run(h.gw.handle_update(callback(h, btn(pend["reply_markup"], f"Accept {pid}"))))
    assert (item(h, pid)["trust"], item(h, pid)["status"]) == ("confirmed", "active")
    # edit
    gid = h.db.one("SELECT memory_id FROM memory_item WHERE subject='Andy' AND status='active'")[0]
    asyncio.run(h.send(f"/memory edit {gid} Andy is his partner and an architect"))
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE text='Andy is his partner and an architect'")[0] == 1
    # forget everything about X: one confirm button, then gone
    add(h, c, "Andy likes orchids")
    asyncio.run(h.send("/memory forget andy"))
    ask_ = outbound(h)[-1]
    assert "Forget everything about 'andy'?" in ask_["text"]
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE subject='Andy' AND status='active'")[0] == 2
    label = next(
        b["text"]
        for row in json.loads(ask_["reply_markup"])["inline_keyboard"]
        for b in row
        if b["text"].startswith("Forget ")
    )
    data = btn(ask_["reply_markup"], label)
    asyncio.run(h.gw.handle_update(callback(h, data, user=STRANGER)))
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE subject='Andy' AND status='active'")[0] == 2
    asyncio.run(h.gw.handle_update(callback(h, data)))
    assert h.db.one("SELECT COUNT(*) FROM memory_item WHERE subject='Andy' AND status='active'")[0] == 0
    # a stranger gets nothing
    n1 = len(outbound(h))
    asyncio.run(h.send("/memory", user_id=STRANGER))
    assert all("remember" not in r["text"] for r in outbound(h)[n1:])


def test_backfill_end_to_end_lease_worker_complete_and_intake(h, monkeypatch, tmp_path):
    from phase1_helpers import MINI_TOKEN

    from agent_harbor.worker import engine_email as W

    h.clock.t = datetime(2026, 10, 29, 2, 0, tzinfo=UTC)
    MB.tick(h.service, h.clock())
    real = MW.run
    settings = type("S", (), {"memory_gate": False, "state_dir": tmp_path})()

    def fake_run(cfg, eng, tick=lambda: True):
        src = eng["args"]["source"]
        cand = (
            {"kind": "routine", "subject": "soccer", "text": "Tuesday 19:00 soccer practice"}
            if src == "calendar"
            else {"kind": "person", "subject": "Andy", "text": "Andy: likely his partner"}
        )
        return real(
            cfg,
            eng,
            tick,
            settings=settings,
            session=lambda *a: ([cand], 0.03),
            rows_for=lambda s, _: (["rows"], {}),
        )

    monkeypatch.setattr(MW, "run", fake_run)
    c = h.client(MINI_TOKEN)
    reg = {
        "protocol_version": 1,
        "hostname": "h",
        "claude_version": "2.1.311",
        "capabilities": {W.ENGINE_CAPABILITY: True},
    }
    assert c.post("/v1/register", json=reg).status_code == 200
    for _ in range(2):
        lease = c.post("/v1/lease/next").json()["task"]
        assert lease["engine"]["mode"] == "preview" and lease["engine"]["model"] == "sonnet"
        res = W.run_engine_task(None, lease, "mini")
        assert res.ok
        eid, fence = lease["execution_id"], lease["fencing_token"]
        r = c.post(
            f"/v1/executions/{eid}/complete",
            json={"fencing_token": fence, "status": "completed", "result": res.result, "cost_usd": 0.03},
        )
        assert r.status_code == 200, r.text
    MB.tick(h.service, h.clock())
    pend = h.db.query("SELECT subject, trust FROM memory_item WHERE status='pending' ORDER BY subject")
    assert [(r["subject"], r["trust"]) for r in pend] == [("Andy", "inferred"), ("soccer", "observed")]
    usage = h.db.query("SELECT kind, model FROM engine_usage")
    assert [(u["kind"], u["model"]) for u in usage] == [("learn", "sonnet"), ("learn", "sonnet")]
    assert not outbound(h, MB.CARD_KIND)  # 02:00: the card waits for 07:40
