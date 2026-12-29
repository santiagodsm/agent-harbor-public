"""Task 0115 (S4): the Family Action Tracker (handoff 2026-10-29 item 5 S4).

Status mapping and allowed transitions; "approved" never shown as complete; links from S1-S3 and
item 1's parked requests through the public API; scope separation; due items in the today/week
summary; switch off = no rows, no exception; /actions; preview `actions`.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from phase1_helpers import AUTH, Harness

from agent_harbor import action_tracker as AT
from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import summaries as SUM
from agent_harbor.awareness import switches as SW
from agent_harbor.db.repository import Database
from agent_harbor.engine import act
from agent_harbor.engine import ops as O
from agent_harbor.incidents import FENCE_BEGIN, FENCE_END

P, S = "owner", "personal:owner"
P2, S2 = "andy", "personal:andy"
NOW = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)  # Monday 08:00 in Denver


@pytest.fixture(autouse=True)
def switches_on(tmp_path):
    p = tmp_path / "awareness.json"
    p.write_text("{}")
    SW.set_path(p)
    yield p
    SW.set_path(None)


def _db(tmp_path) -> Database:
    db = Database(tmp_path / "a.sqlite")
    db.migrate()
    return db


def _new(db, person=P, scope=S, **kw) -> int:
    args = {"title": "Sign the field trip form", "requester": person, "item_owner": person, "origin": "chat"}
    args["created_by"] = kw.pop("created_by", "shelly")
    args.update(kw)
    r = AT.create(db, person, scope, **args)
    assert r.ok, r.text
    return r.data["item_id"]


def _events(db, iid):
    return db.query(
        "SELECT kind, from_status, to_status FROM action_event WHERE item_id=? ORDER BY event_id", (iid,)
    )


# ---- 1. status mapping and transitions --------------------------------------------------------------


def test_status_mapping_matches_the_schema_and_v07_labels():
    sql = (
        __import__("pathlib").Path(AT.__file__).parent / "db/migrations/0047_action_tracker.sql"
    ).read_text()
    assert all(f"'{s}'" in sql for s in AT.STATUSES)
    assert all(f"'{o}'" in sql for o in AT.ORIGINS)
    assert set(AT.LABELS) == set(AT.STATUSES) == set(AT.TRANSITIONS)
    assert AT.LABELS["draft"] == "Captured" and AT.LABELS["reconciling"] == "Checking the result"
    # only completed says done; nothing says approved or complete
    for s, text in AT.LABELS.items():
        assert "approved" not in text.lower() and "complete" not in text.lower(), s
        assert ("done" in text.lower()) == (s == "completed"), s
    for t in AT.TERMINAL:
        assert AT.TRANSITIONS[t] == frozenset()
    assert not AT.allowed("waiting_for_approval", "completed")
    assert AT.allowed("waiting_for_approval", "running") and AT.allowed("waiting_for_approval", "reconciling")
    assert AT.allowed("reconciling", "completed") and AT.allowed("running", "completed")


def test_transitions_are_checked_and_each_writes_one_event(tmp_path):
    db = _db(tmp_path)
    iid = _new(db, due_at="2026-11-06T15:00", due_tz="America/Denver")
    row = db.one("SELECT * FROM action_item WHERE item_id=?", (iid,))
    assert (
        row["status"] == "draft"
        and row["due_at"] == "2026-11-06T22:00:00Z"
        and row["due_tz"] == "America/Denver"
    )
    assert row["owner"] == "owner" and row["person"] == P and row["scope"] == S and row["item_owner"] == P
    assert AT.set_status(db, P, S, iid, "waiting_for_approval", actor="shelly").ok
    bad = AT.set_status(db, P, S, iid, "completed", actor="shelly", detail={"evidence": "x"})
    assert not bad.ok and "approval is not a completion" in bad.text
    assert AT.approve(db, P, S, iid, actor=P, approval_ref="ask-7").data["status"] == "running"
    no_ev = AT.set_status(db, P, S, iid, "completed", actor="shelly")
    assert not no_ev.ok and "evidence" in no_ev.text
    assert AT.set_status(db, P, S, iid, "reconciling", actor="shelly").ok
    r = AT.reconcile(
        db, P, S, iid, actor="shelly", evidence="mail:abc@school", external_ids={"reminder": "R1"}
    )
    assert r.ok and r.data["status"] == "completed"
    row = db.one("SELECT * FROM action_item WHERE item_id=?", (iid,))
    assert row["completed_at"] and json.loads(row["external_ids"]) == {"reminder": "R1"}
    assert json.loads(row["approval_refs"]) == ["ask-7"] and json.loads(row["evidence"]) == [
        "mail:abc@school"
    ]
    # terminal: no way out
    assert not AT.set_status(db, P, S, iid, "running", actor="shelly").ok
    assert [tuple(e) for e in _events(db, iid)] == [
        ("created", None, "draft"),
        ("status", "draft", "waiting_for_approval"),
        ("approval", "waiting_for_approval", "running"),
        ("reconcile", "running", "reconciling"),
        ("reconcile", "reconciling", "completed"),
    ]
    # reject and cancel are separate terminal outcomes
    a, b = _new(db, title="a", status="waiting_for_approval"), _new(db, title="b")
    assert (
        AT.reject(db, P, S, a, actor=P, approval_ref="ask-8", reason="not now").data["status"] == "rejected"
    )
    assert AT.set_status(db, P, S, b, "cancelled", actor=P).ok
    assert not AT.set_status(db, P, S, b, "draft", actor=P).ok
    # bad calls never raise
    assert not AT.create(None, P, S, title="x", requester=P, item_owner=P, origin="chat", created_by=P).ok
    assert not AT.set_status(db, P, S, b, "approved", actor=P).ok
    assert not AT.create(db, P, S, title="", requester=P, item_owner=P, origin="chat", created_by=P).ok
    assert not AT.create(db, P, S, title="x", requester=P, item_owner=P, origin="nope", created_by=P).ok
    assert not AT.create(
        db, P, S, title="x", requester=P, item_owner=P, origin="chat", created_by=P, status="completed"
    ).ok
    assert not AT.create(
        db, P, S, title="x", requester=P, item_owner=P, origin="chat", created_by=P, due_at="2026-11-06T09:00"
    ).ok


def test_update_changes_fields_with_events_but_never_the_status(tmp_path):
    db = _db(tmp_path)
    iid = _new(db)
    r = AT.update(
        db, P, S, iid, actor=P, next_step="print it", assignee="shelly", due_at="2026-11-05", evidence="x"
    )
    assert r.ok and set(r.data["changed"]) == {"next_step", "assignee", "due_at", "due_tz", "evidence"}
    kinds = sorted(e["kind"] for e in _events(db, iid))
    assert kinds == ["assigned", "created", "due", "note"]
    assert not AT.update(db, P, S, iid, status="completed").ok
    assert not AT.update(db, P, S, iid, origin="school").ok
    assert db.one("SELECT status, due_at FROM action_item WHERE item_id=?", (iid,))[:] == (
        "draft",
        "2026-11-05",
    )


# ---- 2. "approved" is never shown as complete -------------------------------------------------------


def test_approved_is_never_rendered_as_complete(tmp_path):
    db = _db(tmp_path)
    run = _new(db, title="Book the dentist", status="waiting_for_approval")
    rec = _new(db, title="Add the school event", status="waiting_for_approval")
    AT.approve(db, P, S, run, actor=P, approval_ref="ask-1")
    AT.approve(db, P, S, rec, actor=P, approval_ref="ask-2", applied=True)
    rows = AT.list_items(db, P, S, "all")
    texts = [AT.render_list(rows, "UTC", "all")]
    for r in rows:
        texts.append(AT.render_item(r, AT.events(db, P, S, r["item_id"]), "UTC").split("\n/actions")[0])
        texts.append(AT.label(r))
    texts += [i["text"] for i in AT.summary_items(db, P, S, "week", NOW, "UTC")]
    data = AT.preview_lease_data(db.conn, {"person": P, "scope": S}, NOW)
    texts.append(AT.preview_run(None, {"person": P, "scope": S, "data": data})["text"].split("Statuses:")[0])
    for t in texts:
        low = t.lower()
        assert "complete" not in low and "done (confirmed)" not in low, t
    labels = {r["item_id"]: AT.label(r) for r in rows}
    assert labels == {run: "OK given, in progress", rec: "OK given, checking the result"}


def test_engine_ops_refuse_completion_from_waiting_and_without_evidence(tmp_path):
    h = Harness(tmp_path)
    with h.db.tx() as c:
        c.execute("INSERT INTO profile_person (person, created_at) VALUES (?, ?)", (P, h.db.now()))
    desk = h.service.engine_desk
    ctx = act.CallContext("shelly", S, P, P, "command", None, None)
    assert all(O.available(op) for op in AT.AVAILABLE_OPS)
    r = desk.call(ctx, "action_create", {"title": "Renew passport", "due": "2026-11-20"})
    assert r.status == "ok", r.text
    iid = r.data["item_id"]
    assert desk.call(ctx, "action_update", {"id": iid, "status": "waiting_for_approval"}).status == "ok"
    r = desk.call(ctx, "action_update", {"id": iid, "status": "completed", "evidence": "x"})
    assert r.status == "refused" and "approval is not a completion" in r.text
    # his OK goes through the real approval path, not action_update (review r1 should-fix 12)
    assert AT.approve(h.db, P, S, iid, actor=P, approval_ref="ask-3").data["status"] == "running"
    r = desk.call(ctx, "action_update", {"id": iid, "status": "completed"})
    assert r.status == "refused" and "evidence" in r.text
    r = desk.call(ctx, "action_update", {"id": iid, "status": "completed", "evidence": "passport mail"})
    assert r.status == "ok" and r.data["status"] == "completed"
    r = desk.call(ctx, "action_update", {"id": iid, "link_kind": "trip", "link_id": "4"})
    assert r.status == "ok"
    shown = desk.call(ctx, "action_show", {"id": iid})
    assert "Done (confirmed)" in shown.text and "trip 4" in shown.text
    c2 = desk.call(ctx, "action_create", {"title": "Call the bank"})
    assert desk.call(ctx, "action_cancel", {"id": c2.data["item_id"]}).status == "ok"
    assert desk.call(ctx, "action_cancel", {"id": c2.data["item_id"]}).status == "refused"
    # every engine change is audited as an engine_action
    assert h.db.one("SELECT COUNT(*) FROM engine_action WHERE type LIKE 'action_%'")[0] >= 6


def test_action_update_cannot_leave_waiting_for_approval(tmp_path):
    """review r1 should-fix 12: the model cannot self-approve with a free-text approval_ref."""
    h = Harness(tmp_path)
    with h.db.tx() as c:
        c.execute("INSERT INTO profile_person (person, created_at) VALUES (?, ?)", (P, h.db.now()))
    desk = h.service.engine_desk
    ctx = act.CallContext("shelly", S, P, P, "command", None, None)
    iid = desk.call(ctx, "action_create", {"title": "Pay the school fee"}).data["item_id"]
    assert desk.call(ctx, "action_update", {"id": iid, "status": "waiting_for_approval"}).status == "ok"
    for to in ("running", "reconciling", "rejected", "completed"):
        r = desk.call(ctx, "action_update", {"id": iid, "status": to, "approval_ref": "ok", "evidence": "x"})
        assert r.status == "refused", (to, r.text)
    assert h.db.one("SELECT status FROM action_item WHERE item_id=?", (iid,))[0] == "waiting_for_approval"
    # field edits while waiting still work; the real approval path still moves it on
    assert desk.call(ctx, "action_update", {"id": iid, "next_step": "wait for him"}).status == "ok"
    r = AT.approve(h.db, P, S, iid, actor=P, approval_ref="ask-9", applied=True)
    assert r.ok and r.data["status"] == "reconciling"
    iid2 = desk.call(ctx, "action_create", {"title": "Book the dentist"}).data["item_id"]
    desk.call(ctx, "action_update", {"id": iid2, "status": "waiting_for_approval"})
    assert AT.reject(h.db, P, S, iid2, actor=P, approval_ref="ask-10").data["status"] == "rejected"


# ---- 3. links from S1-S3 and item 1 through the API -------------------------------------------------


SOURCES = [
    ("school_issue", 3, "school", "Bring a family photo by Friday"),
    ("trip", 4, "travel", "Check in for DEN to MEX"),
    ("subscription_candidate", 9, "subscriptions", "Decide on the streaming renewal"),
    ("run_failure", 12, "failure", "Rerun: needs the helper swap"),
]


def test_links_from_school_travel_subscriptions_and_parked_requests(tmp_path):
    db = _db(tmp_path)
    ids = {}
    for kind, sid, origin, title in SOURCES:
        r = AT.link_source(
            db,
            P,
            S,
            source_kind=kind,
            source_id=sid,
            title=title,
            requester=f"{origin}:job",
            item_owner=P,
            created_by="shelly",
            next_step="look",
            due_at="2026-11-06",
            due_tz="America/Denver",
        )
        assert r.ok and r.data["created"], r.text
        ids[kind] = r.data["item_id"]
        row = db.one("SELECT * FROM action_item WHERE item_id=?", (r.data["item_id"],))
        assert row["origin"] == origin and row["origin_ref"] == f"{kind}:{sid}"
        assert {"kind": kind, "id": str(sid)} in json.loads(row["source_refs"])
        # a producer may call twice: the same item
        again = AT.link_source(
            db,
            P,
            S,
            source_kind=kind,
            source_id=sid,
            title=title,
            requester="x",
            item_owner=P,
            created_by="shelly",
        )
        assert again.ok and again.data == {"item_id": r.data["item_id"], "created": False}
        assert AT.find_by_source(db, P, S, kind, sid)["item_id"] == r.data["item_id"]
    assert db.one("SELECT COUNT(*) FROM action_item")[0] == 4
    # inside the producer's own transaction (a plain connection, default row factory kept)
    conn = sqlite3.connect(tmp_path / "a.sqlite", isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    r = AT.link_source(
        conn,
        P,
        S,
        source_kind="reservation",
        source_id=2,
        title="Dinner Friday",
        requester="travel",
        item_owner=P,
        created_by="shelly",
    )
    conn.execute("COMMIT")
    assert r.ok and conn.row_factory is None
    conn.close()
    # one more source on an existing item
    assert AT.link(db, P, S, ids["trip"], source_kind="mail", source_id="msg-1", actor="shelly").ok
    assert AT.link(db, P, S, ids["trip"], source_kind="mail", source_id="msg-1", actor="shelly").ok  # once
    assert sum(e["kind"] == "linked" for e in _events(db, ids["trip"])) == 1
    assert not AT.link_source(
        db, P, S, source_kind="nope", source_id=1, title="x", requester=P, item_owner=P, created_by=P
    ).ok
    # the preview shows them mapped, the T3 titles fenced
    data = AT.preview_lease_data(db.conn, {"person": P, "scope": S}, NOW)
    text = AT.preview_run(None, {"person": P, "scope": S, "data": data})["text"]
    assert "Linked from: failure 1, school 1, subscriptions 1, travel 2" in text
    assert "draft -> Captured: 5" in text and FENCE_BEGIN in text and FENCE_END in text
    assert text.index(FENCE_BEGIN) < text.index("Bring a family photo") < text.index(FENCE_END)


# ---- 4. scope separation ---------------------------------------------------------------------------


def test_scope_separation(tmp_path):
    db = _db(tmp_path)
    mine = _new(db, title="Mine")
    hers = _new(db, P2, S2, title="Hers", origin="school", origin_ref="school_issue:3")
    # the same source in another scope is another item
    assert _new(db, title="Mine too", origin="school", origin_ref="school_issue:3") != hers
    assert [r["title"] for r in AT.list_items(db, P, S, "all")] == ["Mine", "Mine too"]
    assert [r["title"] for r in AT.list_items(db, P2, S2, "all")] == ["Hers"]
    assert not AT.set_status(db, P, S, hers, "cancelled", actor="shelly").ok
    assert not AT.update(db, P, S, hers, title="x").ok
    assert not AT.link(db, P, S, hers, source_kind="trip", source_id=1, actor="shelly").ok
    assert AT.find_by_source(db, P, S, "school_issue", 3)["title"] == "Mine too"
    assert AT.events(db, P, S, hers) == []
    assert all(i["ref"] != f"actions:{hers}" for i in AT.summary_items(db, P, S, "week", NOW, "UTC"))
    # the same person in another scope sees nothing either
    assert AT.list_items(db, P, "personal:owner:work", "all") == []
    assert db.one("SELECT status FROM action_item WHERE item_id=?", (hers,))[0] == "draft"
    assert mine


def test_engine_op_scope_is_the_callers(tmp_path):
    h = Harness(tmp_path)
    with h.db.tx() as c:
        for p in (P, P2):
            c.execute("INSERT INTO profile_person (person, created_at) VALUES (?, ?)", (p, h.db.now()))
    hers = _new(h.db, P2, S2, title="Hers")
    desk = h.service.engine_desk
    ctx = act.CallContext("shelly", S, P, P, "command", None, None)
    assert desk.call(ctx, "action_show", {"id": hers}).status == "refused"
    assert desk.call(ctx, "action_cancel", {"id": hers}).status == "refused"
    assert "Hers" not in desk.call(ctx, "action_list", {"status": "all"}).text


# ---- 5. due items in the today summary ---------------------------------------------------------------


def test_due_items_in_the_today_and_week_summary(tmp_path):
    db = _db(tmp_path)
    tz = "America/Denver"
    today = _new(db, title="Pay the lunch account", due_at="2026-11-02T17:00", due_tz=tz)
    # task 0141: an overdue bill shows (up to 3 days); an overdue non-money item never nags
    late = _new(db, title="Pay the library fine", due_at="2026-10-31")
    info = _new(db, title="Return the library book", due_at="2026-10-30")
    later = _new(db, title="Book flights", due_at="2026-11-06", due_tz=tz)
    wait = _new(db, title="Approve the reminder", status="waiting_for_approval")
    done = _new(db, title="Old one", due_at="2026-11-02")
    AT.set_status(db, P, S, done, "completed", actor=P, detail={"evidence": "his word"})
    got = SUM.gather(db, P, S, "today", NOW, tz)["items"]
    by = {i["ref"]: i for i in got if i["ref"].startswith("actions:")}
    assert set(by) == {f"actions:{today}", f"actions:{late}", f"actions:{wait}"}
    assert by[f"actions:{today}"]["section"] == "prep" and by[f"actions:{today}"]["text"].startswith(
        "Due: Pay"
    )
    assert "17:00 (America/Denver)" in by[f"actions:{today}"]["text"]
    assert by[f"actions:{late}"]["text"].startswith("Overdue: Pay the library fine")
    assert f"actions:{info}" not in by
    assert (
        by[f"actions:{wait}"]["section"] == "know" and "Waiting for your OK" in by[f"actions:{wait}"]["text"]
    )
    week = {
        i["ref"]: i for i in SUM.gather(db, P, S, "week", NOW, tz)["items"] if i["ref"].startswith("actions:")
    }
    assert f"actions:{later}" in week and week[f"actions:{later}"]["section"] == "deadlines"
    assert f"actions:{done}" not in week
    # lease time: a plain connection works too
    with sqlite3.connect(tmp_path / "a.sqlite") as conn:
        assert len(AT.summary_items(conn, P, S, "today", NOW, tz)) == 3


# ---- 6. switch off: no rows, no exception -------------------------------------------------------------


def test_switch_off_records_nothing_and_never_raises(tmp_path, switches_on):
    db = _db(tmp_path)
    iid = _new(db)
    switches_on.write_text(json.dumps({"action_tracker": False}))
    n0 = (db.one("SELECT COUNT(*) FROM action_item")[0], db.one("SELECT COUNT(*) FROM action_event")[0])
    for r in (
        AT.create(db, P, S, title="x", requester=P, item_owner=P, origin="chat", created_by=P),
        AT.link_source(
            db,
            P,
            S,
            source_kind="school_issue",
            source_id=1,
            title="x",
            requester=P,
            item_owner=P,
            created_by=P,
        ),
        AT.link_source(
            None,
            P,
            S,
            source_kind="run_failure",
            source_id=1,
            title="x",
            requester=P,
            item_owner=P,
            created_by=P,
        ),
        AT.set_status(db, P, S, iid, "running", actor=P),
        AT.update(db, P, S, iid, title="y"),
        AT.link(db, P, S, iid, source_kind="trip", source_id=1, actor=P),
    ):
        assert not r.ok and r.available and r.data == {"reason": "not_enabled"}, r
    assert (
        db.one("SELECT COUNT(*) FROM action_item")[0],
        db.one("SELECT COUNT(*) FROM action_event")[0],
    ) == n0
    assert [
        i for i in SUM.gather(db, P, S, "week", NOW, "UTC")["items"] if i["ref"].startswith("actions:")
    ] == []
    switches_on.write_text("{}")
    assert AT.create(db, P, S, title="x", requester=P, item_owner=P, origin="chat", created_by=P).ok


# ---- 7. /actions in Telegram --------------------------------------------------------------------------


async def test_actions_command_lists_shows_completes_and_cancels(tmp_path):
    h = Harness(tmp_path)
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    a = _new(h.db, title="Sign the form", origin="school", origin_ref="school_issue:3", due_at="2026-11-06")
    b = _new(h.db, title="Call the plumber")
    w = _new(h.db, title="Add the event", status="waiting_for_approval")
    await h.send("/actions")
    text = h.bot.sent()[-1]["text"]
    assert "Open actions (3)" in text and "Call the plumber (Captured)" in text
    assert text.index(FENCE_BEGIN) < text.index("Sign the form") < text.index(FENCE_END)
    await h.send(f"/actions {a}")
    assert (
        f"Action {a}: Captured." in h.bot.sent()[-1]["text"] and "school_issue 3" in h.bot.sent()[-1]["text"]
    )
    await h.send(f"/actions {w} done")
    assert "approval is not a completion" in h.bot.sent()[-1]["text"]
    await h.send(f"/actions {b} done")
    assert "Done (confirmed)" in h.bot.sent()[-1]["text"]
    ev = json.loads(h.db.one("SELECT evidence FROM action_item WHERE item_id=?", (b,))[0])
    assert ev and ev[0].startswith("confirmed by owner in Telegram")
    await h.send(f"/actions {a} cancel")
    assert h.db.one("SELECT status FROM action_item WHERE item_id=?", (a,))[0] == "cancelled"
    await h.send("/actions all")
    assert "Actions (3)" in h.bot.sent()[-1]["text"]
    await h.send("/actions what")
    assert "Usage: /actions" in h.bot.sent()[-1]["text"]
