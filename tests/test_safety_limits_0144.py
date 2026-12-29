"""Task 0144: the three safety limits restored after task 0143b (the owner, 2026-11-17).

1. family calendar / shared-list writes from untrusted triage: 5 a day (executor);
2. agents closing incidents on their own: 5 an hour (incidents.agent_close);
3. proposals from one untrusted triage run: 60 (executor).

Over a limit nothing is dropped: the item waits (defer / stays open) and the digest gets one plain
line. The owner's own chat requests are never limited.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from phase1_helpers import AUTH, Harness

from agent_harbor import incidents as I
from agent_harbor import safety_limits as SL
from agent_harbor.engine import executor as X
from agent_harbor.engine.act import CallContext
from agent_harbor.engine.store import EngineStore

TODAY = date(2026, 11, 8)


def _items() -> list[X.Item]:
    return [X.Item("m1", "<a@x>", "acc", "INBOX", "school@school.example", "School", "Newsletter")]


def _rem(title: str, target: str | None = None) -> dict:
    p = {"type": "reminder", "item": "m1", "title": title, "when": "2026-11-09"}
    if target:
        p["target"] = target
    return p


# ---- 1. family writes: 5 a day -------------------------------------------------------------------


def test_family_writes_held_past_five_a_day_default_role_unlimited():
    assert X.FAMILY_WRITES_PER_DAY_SAFETY_LIMIT == 5
    props = [_rem(f"F{i}", "family") for i in range(7)] + [_rem(f"D{i}") for i in range(30)]
    ds = X.decide(props, _items(), X.Policy(today=TODAY, writes_today={"family": 1, "default": 400}))
    fam = [d for d in ds if d.payload.get("target") == "family"]
    assert [d.level for d in fam] == ["tell"] * 4 + ["defer"] * 3  # 1 earlier today + 4 = 5
    assert all(d.reason.startswith(X.SAFETY_REASON_FAMILY) for d in fam[4:])
    assert fam[4].payload["title"] == "F4"  # the held write keeps its payload (the digest names it)
    assert {d.level for d in ds if d.payload.get("target") == "default"} == {"silent"}  # no limit


def test_family_limit_on_texts_too():
    items = [X.TextItem("t1", "g1", "c1", "+15550001", "contact", relevance="action")]
    props = [
        {"type": "reminder", "item": "t1", "title": f"F{i}", "when": "2026-11-09", "target": "family"}
        for i in range(3)
    ]
    ds = X.decide_text(props, items, X.Policy(today=TODAY, writes_today={"family": 4}))
    writes = [d for d in ds if d.type == "reminder"]
    assert writes, [(d.level, d.reason) for d in ds]
    assert [d.level for d in writes] == ["tell", "defer", "defer"]
    assert "from text" in writes[1].reason


# ---- 3. proposals: 60 per run --------------------------------------------------------------------


def test_proposals_past_sixty_are_held_not_dropped():
    assert X.PROPOSALS_PER_RUN_SAFETY_LIMIT == 60
    props = [_rem(f"R{i}") for i in range(64)] + [{"type": "nope", "item": "m1"}]
    ds = X.decide(props, _items(), X.Policy(today=TODAY))
    assert len(ds) == 65  # every proposal gets a decision (recorded)
    assert {d.level for d in ds[:60]} == {"silent"}
    assert [d.level for d in ds[60:64]] == ["defer"] * 4
    assert all(d.reason.startswith(X.SAFETY_REASON_PROPOSALS) for d in ds[60:64])
    assert ds[60].payload["title"] == "R60"
    assert ds[64].level == "reject"  # an invalid one stays rejected
    # under the limit nothing changes
    assert {d.level for d in X.decide(props[:60], _items(), X.Policy(today=TODAY))} == {"silent"}


# ---- 2. incident closes: 5 an hour for agents on their own ----------------------------------------


def _incidents(h, n):
    ids = [
        I.record_event(h.db, I.harbor_event(f"svc{i}", "alert", "warning", f"S{i}", "down", f"k{i}"))
        for i in range(n)
    ]
    h.clock.advance(I.AGENT_CLOSE_QUIET_S + 60)
    return ids


def _close(h, iid, task_id=None, conv=None):
    ctx = CallContext("shelly", "personal:owner", "owner", "shelly", "chat", task_id, conv)
    return h.service.engine_desk.call(
        ctx, "incident_close", {"id": iid, "evidence": "curl answers 200 since 12:01", "reason": "back up"}
    )


def test_agent_closes_on_their_own_wait_past_five_an_hour(tmp_path):
    h = Harness(tmp_path)
    assert I.AGENT_CLOSES_PER_HOUR_SAFETY_LIMIT == 5
    sh = int(h.db.conversation_for(AUTH, 77, I.TOPIC_KEY, I.TOPIC_NAME, "mini-worker")["conversation_id"])
    ids = _incidents(h, 7)
    for i in ids[:5]:
        assert _close(h, i, conv=sh).status == "ok"
    held = _close(h, ids[5], conv=sh)
    assert held.status == "refused" and "safety limit" in held.text and "check again in" in held.text
    assert I.incident(h.db, ids[5])["status"] == "open"  # waits, nothing changed
    rows = h.db.query("SELECT entity FROM audit_event WHERE operation='incident.close_held'")
    assert [r["entity"] for r in rows] == [f"incident:{ids[5]}"]
    # the hour rolls over: it may close again
    h.clock.advance(3601)
    assert _close(h, ids[5], conv=sh).status == "ok"


def test_closes_owner_asked_for_are_unlimited_and_not_counted(tmp_path):
    h = Harness(tmp_path)
    sh = int(h.db.conversation_for(AUTH, 77, I.TOPIC_KEY, I.TOPIC_NAME, "mini-worker")["conversation_id"])
    ids = _incidents(h, 9)
    his = h.db.create_task(sh, "close the stale ones", "mini-worker", source_update_id=424242)
    child = h.db.create_task(sh, "close #8", "mini-worker")
    with h.db.tx() as c:
        c.execute("UPDATE task SET spawned_by=? WHERE task_id=?", (his, child))
    auto = h.db.create_task(sh, "selfheal follow-up", "mini-worker")  # no Telegram update
    assert I.requested_by_owner(h.db, his) and I.requested_by_owner(h.db, child)
    assert not I.requested_by_owner(h.db, auto) and not I.requested_by_owner(h.db, None)
    for i in ids[:7]:  # past the limit: his request
        assert _close(h, i, task_id=his, conv=sh).status == "ok"
    assert _close(h, ids[7], task_id=child, conv=sh).status == "ok"  # spawned from his request
    assert I.automatic_agent_closes_last_hour(h.db) == 0  # his closes do not use up the limit
    assert _close(h, ids[8], task_id=auto, conv=sh).status == "ok"
    assert I.automatic_agent_closes_last_hour(h.db) == 1


# ---- the digest line -----------------------------------------------------------------------------


def test_digest_has_one_plain_line_per_limit(tmp_path):
    h = Harness(tmp_path)
    db = h.db
    since = db.clock() - timedelta(minutes=1)
    store = EngineStore(db)
    who = {"caller": "shelly", "scope": "personal:owner", "owner": "owner", "origin": "item:mail:<a@x>"}

    def held(typ, title, reason):
        aid, _ = store.propose_action(
            **who, type_=typ, target="reminders:family", payload={"title": title, "target": "family"}
        )
        with db.tx() as c:
            c.execute(
                "UPDATE engine_action SET decision='defer', reason=?, state='proposed' WHERE action_id=?",
                (reason, aid),
            )

    for t in ("Bake sale", "Field trip", "Picture day", "Pizza night", "Choir", "Art show", "Gym"):
        held("reminder", t, f"{X.SAFETY_REASON_FAMILY}: 5 family writes from email today (limit 5)")
    held("calendar_event", "Extra", f"{X.SAFETY_REASON_PROPOSALS}: more than 60 in one email run")
    held("reminder", "Off", "reminders are off until the permissions session")  # not a safety hold
    iid = I.record_event(db, I.harbor_event("svc", "alert", "warning", "S", "down", "k"))
    db.audit("agent:shelly", "incident.close_held", "held", entity=f"incident:{iid}")
    db.audit("agent:shelly", "incident.close_held", "held", entity=f"incident:{iid}")  # twice: once

    secs = SL.digest_section(db, "personal:owner", db.clock(), "UTC", since)
    assert len(secs) == 1
    title, lines, counts = secs[0]
    assert title == "Safety limits" and counts is True
    assert len(lines) == 3, lines
    fam, props, inc = lines
    assert fam.startswith("- Safety limit: 7 family calendar/list item(s)") and "limit 5 a day" in fam
    assert "Bake sale; Field trip; Picture day; Pizza night; Choir and 2 more" in fam
    assert "1 suggestion(s) past 60" in props
    assert f"#{iid}" in inc and "still open" in inc and inc.count(f"#{iid}") == 2  # named + status
    # another scope gets its own engine rows and no machine incidents
    assert SL.digest_section(db, "family:shared", db.clock(), "UTC", since) == []
    # nothing held since a later point: no section at all
    later = datetime.now(UTC) + timedelta(days=3650)
    assert SL.digest_section(db, "personal:owner", db.clock(), "UTC", later) == []


def test_digest_section_is_registered():
    from agent_harbor.engine import matters as M
    from agent_harbor.engine import web_path  # noqa: F401 - registers the engine digest sections

    assert SL.digest_section in M.DIGEST_EXTRAS


def test_text_reply_held_by_the_proposals_limit_is_recorded_as_held():
    """Review fix: the coordinator's recheck accepts a held (defer) reply; it is not rejected."""
    from agent_harbor import messages as MSG

    it = X.TextItem("t1", "g1", "c1", "+15550001", "contact", relevance="action", needs_reply=True)
    props = [{"type": "mark_handled", "item": "t1"} for _ in range(60)]
    props.append({"type": "text_reply", "item": "t1", "body": "Sounds good, see you at 5"})
    ds = X.decide_text(props, [it], X.Policy(today=TODAY))
    reply = ds[-1]
    assert reply.type == "text_reply" and reply.level == "defer", (reply.level, reply.reason)
    assert reply.reason.startswith(X.SAFETY_REASON_PROPOSALS)
    m = {"key": "t1", "guid": "g1", "chat_guid": "c1", "handle": "+15550001", "sender_kind": "contact",
         "is_group": False, "service": "iMessage"}
    v = {"relevance": "action", "needs_reply": True}
    assert MSG._recheck(reply.as_dict(), m, v, True, True) is None


def test_his_approved_critical_close_does_not_use_up_the_agents_limit(tmp_path):
    h = Harness(tmp_path)
    crit = I.record_event(h.db, I.harbor_event("disk", "alert", "critical", "Disk full", "0 B", "kc"))
    h.clock.advance(I.AGENT_CLOSE_QUIET_S + 60)
    assert I.agent_close(h.db, crit, "shelly", "df -h shows 40 GB free", "cleaned", approved=True)[0]
    assert I.automatic_agent_closes_last_hour(h.db) == 0
