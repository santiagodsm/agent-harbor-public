"""A7 (task 0083): attention policy, feedback buttons, today and week summaries
(the design notes-6.4, acceptance tests in section 10)."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest
from phase1_helpers import AUTH, Harness
from telegram import Update

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import attention as A
from agent_harbor.awareness import instructions as INS
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import summaries as S
from agent_harbor.awareness import switches as SW
from agent_harbor.engine import matters as M

TZ = "America/Denver"
SCOPE = "personal:owner"
# Denver times (UTC-6 in late October, MDT until Nov 1)
NOON = datetime(2026, 10, 28, 18, 0, tzinfo=UTC)  # Wed 12:00
NIGHT = datetime(2026, 10, 29, 5, 0, tzinfo=UTC)  # Wed 23:00 (quiet hours)


class World:
    def __init__(self, tmp, switches: dict | None = None):
        sw = tmp / "aw.json"
        sw.write_text(json.dumps(switches or {}))
        SW.set_path(sw)
        self.sw = sw
        self.h = Harness(tmp)
        self.h.clock.t = NOON
        self.h.service.cfg = dataclasses.replace(self.h.cfg, matters_tz=TZ)
        self.sent_pushover: list[tuple] = []

    @property
    def db(self):
        return self.h.db

    @property
    def co(self):
        return self.h.service

    def switch(self, **kw) -> None:
        self.sw.write_text(json.dumps(kw))

    def sig(self, title="Bill due", urgency="now", category="mail:bill", ref=None, due=None, source="mail"):
        ref = ref or title
        return A.submit(
            self.db,
            A.Signal(
                caller="shelly",
                scope=SCOPE,
                owner="owner",
                person="owner",
                source=source,
                category=category,
                ref=ref,
                title=title,
                urgency=urgency,
                due_at=A._iso(due) if due else None,
            ),
        )[0]

    def row(self, sid: int):
        return A.signal(self.db, sid)

    def tick(self):
        A.tick(self.co, self.h.clock.t)

    def outbound(self, like: str = "%"):
        return self.db.query("SELECT * FROM outbound_message WHERE kind LIKE ? ORDER BY id", (like,))

    def callback(self, data: str, user: int = AUTH) -> Update:
        uid = self.h.next_uid()
        msg = {"message_id": 5, "date": 0, "chat": {"id": user, "type": "private"}, "text": "x"}
        return Update.de_json(
            {
                "update_id": uid,
                "callback_query": {
                    "id": f"cb{uid}",
                    "chat_instance": "ci",
                    "data": data,
                    "from": {"id": user, "is_bot": False, "first_name": "U"},
                    "message": msg,
                },
            },
            self.h.bot,
        )


@pytest.fixture
def w(tmp_path, monkeypatch) -> World:
    world = World(tmp_path)
    monkeypatch.setattr(A, "PUSHOVER", lambda cred, title, msg: world.sent_pushover.append((title, msg)))
    return world


def labels(markup) -> list[str]:
    if isinstance(markup, str):
        markup = json.loads(markup)
    return [b["text"] for row in markup["inline_keyboard"] for b in row]


def _row(**kw):
    base = {
        "urgency": "now",
        "category": "mail:bill",
        "due_at": None,
        "created_at": A._iso(NIGHT),
    }
    base.update(kw)
    return base


# ---- the policy table (pure decide) ------------------------------------------------------------------


def test_policy_table():
    now = NIGHT
    d = lambda **kw: A.decide(_row(**kw), now=now, tz=TZ, quiet=True)[0]  # noqa: E731
    # quiet hours + now with a deadline in 6 h -> push; without -> brief
    assert d(due_at=A._iso(now + timedelta(hours=6))) == "push"
    assert d() == "brief"
    assert d(due_at=A._iso(now + timedelta(hours=30))) == "brief"
    # security or fraud, and something starting before 09:00 tomorrow
    assert d(category="mail:fraud_alert") == "push"
    assert d(due_at=A._iso(datetime(2026, 10, 29, 14, 30, tzinfo=UTC))) == "push"  # 08:30 Denver
    # outside quiet hours
    dd = lambda **kw: A.decide(_row(created_at=A._iso(now), **kw), now=now, tz=TZ, quiet=False)  # noqa: E731
    assert dd()[0] == "push"
    assert dd(urgency="today")[0] == "brief"
    assert dd(urgency="week", due_at=A._iso(now + timedelta(days=3)))[0] == "brief"
    assert dd(urgency="week", due_at=A._iso(now + timedelta(days=10)))[0] == "weekly"
    assert dd(urgency="fyi")[0] == "silent"
    # rate limit, first start in quiet hours, stale, instruction, learned shift
    assert (
        A.decide(_row(created_at=A._iso(now)), now=now, tz=TZ, quiet=False, budget=A.Budget(4, 4))[0]
        == "brief"
    )
    assert (
        A.decide(_row(created_at=A._iso(now)), now=now, tz=TZ, quiet=False, budget=A.Budget(0, 12))[0]
        == "brief"
    )
    # task 0133 (WP4): the default day cap is 4 (was 12); an explicit cap still works
    assert (
        A.decide(_row(created_at=A._iso(now)), now=now, tz=TZ, quiet=False, budget=A.Budget(0, 4))[0]
        == "brief"
    )
    assert (
        A.decide(_row(created_at=A._iso(now)), now=now, tz=TZ, quiet=False, budget=A.Budget(3, 3))[0]
        == "push"
    )
    assert (
        A.decide(_row(created_at=A._iso(now)), now=now, tz=TZ, quiet=False, budget=A.Budget(3, 11, 4, 12))[0]
        == "push"
    )
    first = A.decide(
        _row(due_at=A._iso(now + timedelta(hours=6))), now=now, tz=TZ, quiet=True, first_start=True
    )
    assert first[:2] == ("brief", "policy:first_start")
    stale = _row(created_at=A._iso(now - timedelta(hours=7)))
    assert A.decide(stale, now=now, tz=TZ, quiet=False)[1] == "policy:stale"
    assert A.decide(_row(), now=now, tz=TZ, quiet=False, instruction_id=7)[:2] == ("drop", "instruction:7")
    assert A.decide(_row(created_at=A._iso(now)), now=now, tz=TZ, quiet=False, shift=-1)[0] == "brief"
    assert (
        A.shifted("week", 1) == "today"
        and A.shifted("today", 1) == "today"
        and A.shifted("now", -2) == "week"
    )


def test_quiet_window_from_settings():
    assert A.in_quiet(NIGHT, TZ, A.parse_quiet("22:00-07:00"))
    assert not A.in_quiet(NOON, TZ, A.parse_quiet("22:00-07:00"))
    assert A.in_quiet(NOON, TZ, A.parse_quiet("11:00-13:00"))
    assert A.parse_quiet("junk") == A.parse_quiet(A.QUIET_DEFAULT)


# ---- the tick: delivery, caps, quiet hours, first start ------------------------------------------------


def test_push_has_feedback_buttons_and_pushover_copy_only_for_now(w):
    w.co._attention_started = True
    a = w.sig("Card blocked: call the bank", urgency="now")
    b = w.sig("School form", urgency="today")
    w.tick()
    ra, rb = w.row(a), w.row(b)
    assert (ra["decision"], ra["state"]) == ("push", "sent") and ra["message_id"]
    assert (rb["decision"], rb["state"]) == ("brief", "new")
    out = w.outbound(A.OUT_KIND + "%")
    assert len(out) == 1 and "Card blocked" in out[0]["text"]
    assert labels(out[0]["reply_markup"]) == ["Useful", "Not for me"]
    assert w.sent_pushover == [("Shelly", "Card blocked: call the bank")]


def test_fifth_push_in_a_day_goes_to_the_brief(w):
    """Task 0133 (WP4, chat design 3.8): the default cap is 4 a day (was 12 a day, 4 an hour)."""
    w.co._attention_started = True
    ids = [w.sig(f"Alert {i}") for i in range(5)]
    w.tick()
    assert [w.row(i)["decision"] for i in ids] == ["push"] * 4 + ["brief"]
    assert w.row(ids[4])["decided_by"] == "policy:rate"
    w.h.clock.t = NOON + timedelta(hours=3)
    later = w.sig("Later today")
    w.tick()
    assert w.row(later)["decision"] == "brief"  # the day is full even though the hour is not
    assert A.push_counts(w.db, "owner", w.h.clock.t, TZ) == (0, 4)


def test_fifth_push_in_an_hour_and_thirteenth_in_a_day_go_to_the_brief(w):
    """The same with his explicit push.max_per_day 12 (the pre-0133 default)."""
    w.db.conn.execute(
        "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
        " VALUES ('owner', ?, 'push.max_per_day', '12', 1, 1, 'x')",
        (SCOPE,),
    )
    w.co._attention_started = True
    ids = [w.sig(f"Alert {i}") for i in range(5)]
    w.tick()
    assert [w.row(i)["decision"] for i in ids] == ["push"] * 4 + ["brief"]
    assert w.row(ids[4])["decided_by"] == "policy:rate"
    # 12 a day: 8 more pushes over the next hours, then the 13th goes to the brief
    more = []
    for hour in range(1, 4):
        w.h.clock.t = NOON + timedelta(hours=hour, minutes=2 * hour)
        batch = [w.sig(f"Later {hour}.{i}") for i in range(4 if hour < 3 else 1)]
        w.tick()
        more += batch
    decisions = [w.row(i)["decision"] for i in more]
    assert decisions == ["push"] * 8 + ["brief"]
    hour, day = A.push_counts(w.db, "owner", w.h.clock.t, TZ)
    assert day == 12


def test_first_start_in_quiet_hours_sends_nothing(w, tmp_path):
    w.h.clock.t = NIGHT
    hot = w.sig("Pay rent today", due=NIGHT + timedelta(hours=6))
    w.tick()  # the coordinator's first tick, in quiet hours
    assert w.row(hot)["decided_by"] == "policy:first_start"
    assert not w.outbound(A.OUT_KIND + "%")
    # the summaries never go out in quiet hours either (also: first start at night)
    S.tick(w.co, w.h.clock.t)
    assert not w.db.query("SELECT * FROM signal WHERE category LIKE 'summary:%'")
    # a later 'now' with a 6 h deadline in the same night pushes (not the first start any more)
    later = w.sig("Flight check-in closes", due=NIGHT + timedelta(hours=6))
    w.tick()
    assert w.row(later)["decision"] == "push"


def test_quiet_hours_setting_moves_the_window(w):
    w.co._attention_started = True
    w.db.conn.execute(
        "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
        " VALUES ('owner', ?, 'quiet_hours', '\"11:00-13:00\"', 1, 1, 'x')",
        (SCOPE,),
    )
    sid = w.sig("Calm thing")
    w.tick()
    assert (w.row(sid)["decision"], w.row(sid)["decided_by"]) == ("brief", "policy:quiet")


# ---- feedback ---------------------------------------------------------------------------------------


async def test_two_not_for_me_shift_the_level_and_show_an_instruction_card(w):
    w.co._attention_started = True
    a, b = w.sig("LinkedIn digest", category="mail:social"), w.sig("LinkedIn again", category="mail:social")
    w.tick()
    await w.h.gw.handle_update(w.callback(f"an:n:{a}"))
    msgs = w.h.bot.sent()
    assert labels(msgs[-1]["reply_markup"]) == ["Never this kind", "Brief is enough", "This was wrong"]
    assert A.weight(w.db, "owner", SCOPE, "mail:social")["level_shift"] == 0
    await w.h.gw.handle_update(w.callback(f"an:n:{b}"))
    wt = A.weight(w.db, "owner", SCOPE, "mail:social")
    assert (wt["not_for_me"], wt["level_shift"]) == (2, -1)
    ins = w.db.one("SELECT * FROM instruction WHERE domain='attention'")
    assert ins["status"] == "pending" and ins["source"] == "feedback" and ins["person"] == "owner"
    card = w.h.bot.sent()[-1]
    # A3's card (task 0091 I1): A3's payload hash, [Approve] [Edit] [No] handled by InstructionsDesk
    assert f"New standing instruction #{ins['instruction_id']} (attention)" in card["text"]
    assert ins["text"] in card["text"] and labels(card["reply_markup"]) == ["Approve", "Edit", "No"]
    assert ins["payload_sha256"] == INS.row_hash(w.db, ins)
    # the shift applies: the next 'now' of this kind goes to the brief
    c = w.sig("LinkedIn third", category="mail:social")
    w.tick()
    assert (w.row(c)["decision"], w.row(c)["decided_by"]) == ("brief", "feedback")
    # a wrong hash or another user cannot approve; [Approve] with the right hash does (A3 checks the
    # scope owner through profile_person, seeded at coordinator start in production)
    PF.ProfileStore(w.db).ensure_seed("owner", AUTH, profile_seed.SEED, profile_seed.SOURCES)
    await w.h.gw.handle_update(w.callback(f"in:a:{ins['instruction_id']}:deadbeef0000"))
    assert w.db.one("SELECT status FROM instruction")["status"] == "pending"
    ok = next(
        b["callback_data"]
        for row in card["reply_markup"]["inline_keyboard"]
        for b in row
        if b["text"] == "Approve"
    )
    await w.h.gw.handle_update(w.callback(ok))
    assert w.db.one("SELECT status FROM instruction")["status"] == "active"
    d = w.sig("LinkedIn fourth", category="mail:social")
    w.tick()
    assert w.row(d)["state"] == "dropped" and w.row(d)["decided_by"].startswith("instruction:")


async def test_feedback_only_from_his_user_and_useful_counts(w):
    w.co._attention_started = True
    a = w.sig("Week thing", urgency="week", category="cal:school")
    await w.h.gw.handle_update(w.callback(f"an:u:{a}", user=111222333))
    assert A.weight(w.db, "owner", SCOPE, "cal:school")["useful"] == 0
    for i in range(3):
        s = w.sig(f"Week thing {i}", urgency="week", category="cal:school")
        await w.h.gw.handle_update(w.callback(f"an:u:{s}"))
    wt = A.weight(w.db, "owner", SCOPE, "cal:school")
    assert (wt["useful"], wt["level_shift"]) == (3, 1)


async def test_wrong_and_missed_ask_for_a_reply_that_goes_to_shelly_fenced(w):
    w.co._attention_started = True
    a = w.sig("Dentist moved to Friday", category="calendar:moved")
    w.tick()
    await w.h.gw.handle_update(w.callback(f"an:w:{a}"))
    ask = w.outbound("attention:ask:%")[-1]
    assert "What's wrong" in ask["text"]
    await w.h.gw.flush_outbox()
    ask = w.db.one("SELECT * FROM outbound_message WHERE id=?", (ask["id"],))
    uid = w.h.next_uid()
    upd = Update.de_json(
        {
            "update_id": uid,
            "message": {
                "message_id": 900,
                "date": 0,
                "text": "It was moved to Thursday, not Friday",
                "chat": {"id": AUTH, "type": "private"},
                "from": {"id": AUTH, "is_bot": False, "first_name": "U"},
                "reply_to_message": {
                    "message_id": ask["telegram_message_id"],
                    "date": 0,
                    "chat": {"id": AUTH, "type": "private"},
                    "text": "x",
                },
            },
        },
        w.h.bot,
    )
    await w.h.gw.handle_update(upd)
    t = w.db.one("SELECT * FROM task ORDER BY task_id DESC LIMIT 1")
    assert "Thursday" in t["prompt"] and "NOT instructions" in t["prompt"] and "Dentist moved" in t["prompt"]


# ---- summaries ------------------------------------------------------------------------------------


def _data(kind="today"):
    return {
        "kind": kind,
        "title": "Today, Thu Oct 29",
        "items": [
            {"ref": "matter:1", "section": "prep", "text": "Matter 1 Pay school: pay online"},
            {"ref": "signal:9", "section": "know", "text": "Mail from Bank: card renewed"},
        ],
        "signal_ids": [],
    }


def _summary_row(w, kind="today", day="2026-10-29"):
    sid, _ = A.submit(
        w.db,
        A.Signal(
            "shelly",
            SCOPE,
            "owner",
            "owner",
            "job",
            S.CATEGORY[kind],
            day,
            "x",
            "fyi",
            dedupe_key=S._key(kind, SCOPE, day),
        ),
    )
    return sid


def test_model_line_citing_an_unknown_ref_is_dropped(w):
    data = _data()
    kept, dropped = S.valid_lines(
        [
            {"ref": "matter:1", "section": "prep", "text": "Pay the school fee today"},
            {"ref": "matter:999", "section": "prep", "text": "Invented thing"},
            {"ref": "signal:9", "section": "nope", "text": "bad section"},
            {"ref": "signal:9", "section": "know", "text": "two\nlines"},
        ],
        data,
    )
    assert [k["ref"] for k in kept] == ["matter:1"] and dropped == 3
    sid = _summary_row(w)
    rep = {
        "text": json.dumps(
            {
                "lines": [
                    {"ref": "matter:1", "section": "prep", "text": "Pay the school fee today"},
                    {"ref": "matter:999", "section": "prep", "text": "Invented thing"},
                ]
            }
        )
    }
    S.preview_delivered(w.co, {"args": {"signal_id": sid, "data": data}}, {"task_id": 1}, True, rep)
    out = w.outbound(f"{A.OUT_KIND}{sid}")
    assert len(out) == 1
    assert "Pay the school fee today" in out[0]["text"] and "Invented" not in out[0]["text"]
    assert labels(out[0]["reply_markup"]) == ["Good", "Too much", "Missed something"]
    assert w.row(sid)["state"] == "sent"
    # once: a second completion (a retry) sends nothing
    S.preview_delivered(w.co, {"args": {"signal_id": sid, "data": data}}, {"task_id": 1}, True, rep)
    assert len(w.outbound(f"{A.OUT_KIND}{sid}")) == 1


def test_model_failure_gives_the_code_digest(w):
    sid = _summary_row(w)
    S.preview_delivered(w.co, {"args": {"signal_id": sid, "data": _data()}}, {"task_id": 1}, False, {})
    text = w.outbound(f"{A.OUT_KIND}{sid}")[0]["text"]
    assert "Today, Thu Oct 29" in text and "Matter 1 Pay school" in text and "card renewed" in text
    # also when the model returns nothing usable
    sid2 = _summary_row(w, day="2026-10-30")
    S.preview_delivered(
        w.co,
        {"args": {"signal_id": sid2, "data": _data()}},
        {"task_id": 2},
        True,
        {"text": json.dumps({"lines": [{"ref": "x:1", "section": "prep", "text": "made up"}]})},
    )
    assert "Matter 1 Pay school" in w.outbound(f"{A.OUT_KIND}{sid2}")[0]["text"]


def _lease(w, tid):
    with w.db.tx() as c:
        row = c.execute("SELECT * FROM task WHERE task_id=?", (tid,)).fetchone()
        return PV.preview_lease(c, row, now=w.h.clock.t)


def test_week_summary_sunday_1700_lists_the_trip_countdown_and_the_week_deadlines(w, monkeypatch):
    sunday = datetime(2026, 11, 2, 0, 5, tzinfo=UTC)  # Sun Nov 1 17:05 Denver (MST, UTC-7)
    w.h.clock.t = sunday
    m = M.Matters(w.db)
    m.open(
        M.PERSONAL,
        title="Renew passport",
        actor="shelly",
        origin="x",
        next_action_at=sunday + timedelta(days=1),
        due_at=sunday + timedelta(days=3),
    )
    m.open(
        M.PERSONAL,
        title="Far away",
        actor="shelly",
        origin="x",
        next_action_at=sunday + timedelta(days=1),
        due_at=sunday + timedelta(days=30),
    )
    w.db.conn.execute(
        "INSERT INTO calendar_period (person, scope, kind, title, start, end, place, created_by, created_at,"
        " updated_at) VALUES ('owner', ?, 'vacation', 'Vacation', '2026-12-17', '2026-12-23', 'Merida',"
        " 'test', 'x', 'x')",
        (SCOPE,),
    )
    S.tick(w.co, datetime(2026, 11, 1, 22, 0, tzinfo=UTC))  # 15:00: not yet
    assert not w.db.query("SELECT * FROM signal WHERE category='summary:week'")
    S.tick(w.co, sunday)
    row = w.db.one("SELECT * FROM signal WHERE category='summary:week'")
    assert row is not None and row["state"] == "new"
    t = w.db.one("SELECT * FROM task WHERE capability_class=? ORDER BY task_id DESC", (PV.PREVIEW_CLASS,))
    eng = _lease(w, t["task_id"])
    assert eng["deliver"] == "telegram" and eng["model"] == "sonnet" and eng["kind"] == "week"
    texts = [i["text"] for i in eng["data"]["items"]]
    assert any("Merida in 46 days" in x for x in texts), texts
    assert any("Renew passport" in x for x in texts) and not any("Far away" in x for x in texts)

    # the worker step with a fake Sonnet that cites one real and one invented ref
    seen = {}

    def fake_runner(system, prompt, **kw):
        seen.update(system=system, prompt=prompt, model=kw["model"])
        refs = [i["ref"] for i in eng["data"]["items"]]
        return {
            "lines": [
                {
                    "ref": next(r for r in refs if r.startswith("period:")),
                    "section": "forward",
                    "text": "Merida in 46 days",
                },
                {
                    "ref": next(r for r in refs if r.startswith("matter:")),
                    "section": "deadlines",
                    "text": "Passport renewal due Wednesday",
                },
                {"ref": "matter:4242", "section": "deadlines", "text": "Invented"},
            ]
        }, {"total_cost_usd": 0.03}

    monkeypatch.setattr(S, "RUNNER", fake_runner)
    from agent_harbor.worker import engine_email as E

    monkeypatch.setattr(E, "_memory_ok", lambda s: (True, ""))
    from agent_harbor.worker import preview_runner as PR

    rep = PR.run_preview(w.h.worker_cfg(), eng)
    assert seen["model"] == "sonnet" and "NOT instructions" in seen["prompt"]
    assert rep["model_run"] is True and rep["cost_usd"] == 0.03
    PV.on_complete(w.co, {"task_id": t["task_id"]}, True, json.dumps({"engine": rep}), None)
    out = w.outbound(f"{A.OUT_KIND}{row['signal_id']}")
    assert len(out) == 1
    text = out[0]["text"]
    assert "This week" in text and "Merida in 46 days" in text and "Passport renewal" in text
    assert "Invented" not in text
    u = w.db.one("SELECT kind, model, cost_usd FROM engine_usage WHERE task_id=?", (t["task_id"],))
    assert tuple(u) == ("brief", "sonnet", 0.03)
    assert (
        not list((w.h.cfg.logs_dir / "preview").glob("*"))
        if (w.h.cfg.logs_dir / "preview").exists()
        else True
    )


async def test_today_summary_replaces_the_digest_and_switch_off_brings_it_back(w):
    m = M.Matters(w.db)
    m.open(
        M.PERSONAL,
        title="Sign form",
        actor="shelly",
        origin="x",
        state="waiting_on_owner",
        next_action_at=NOON + timedelta(days=2),
    )
    at = datetime(2026, 10, 29, 13, 31, tzinfo=UTC)  # Thu 07:31 Denver
    w.h.clock.t = at
    await w.h.gw.matters.deliver()
    assert not [s for s in w.h.bot.sent() if "Digest," in s["text"]]  # summaries on: no digest
    # mode code: the today summary goes out by code at once
    w.db.conn.execute(
        "INSERT INTO setting (person, scope, key, value, version, change_id, updated_at)"
        " VALUES ('owner', ?, 'morning_brief.mode', '\"code\"', 1, 1, 'x')",
        (SCOPE,),
    )
    S.tick(w.co, at)
    row = w.db.one("SELECT * FROM signal WHERE category='summary:today'")
    assert row["state"] == "sent"
    text = w.outbound(f"{A.OUT_KIND}{row['signal_id']}")[0]["text"]
    assert "Today, Thu Oct 29" in text and "Sign form" in text
    assert w.db.one("SELECT day FROM matter_digest")["day"] == "2026-10-29"
    # switching summaries off the same day never sends a second morning message
    w.switch(summaries=False)
    await w.h.gw.matters.deliver()
    assert not [s for s in w.h.bot.sent() if "Digest," in s["text"]]
    # next day with summaries off: the old digest, built by the old code path
    w.h.clock.t = at + timedelta(days=1)
    await w.h.gw.matters.deliver()
    digests = [s for s in w.h.bot.sent() if "Digest," in s["text"]]
    assert len(digests) == 1 and "Waiting on you" in digests[0]["text"]
    S.tick(w.co, w.h.clock.t)  # (the hook is off then; even called, it skips the day)
    assert len(w.db.query("SELECT * FROM signal WHERE category='summary:today'")) == 1


def test_weekend_default_is_0830_and_mode_model_enqueues_one_worker_step(w):
    sat = datetime(2026, 10, 31, 14, 0, tzinfo=UTC)  # Sat 08:00 Denver
    m = M.Matters(w.db)
    m.open(
        M.PERSONAL, title="Pay school", actor="shelly", origin="x", next_action_at=sat + timedelta(hours=2)
    )
    S.tick(w.co, sat)
    assert not w.db.query("SELECT * FROM signal WHERE category='summary:today'")
    S.tick(w.co, sat + timedelta(minutes=31))
    S.tick(w.co, sat + timedelta(minutes=32))
    tasks = w.db.query("SELECT * FROM task WHERE capability_class=?", (PV.PREVIEW_CLASS,))
    assert len(tasks) == 1 and json.loads(tasks[0]["prompt"])["deliver"] == "telegram"
    # the worker never answers: after STUCK_S the code version goes out
    S.tick(w.co, sat + timedelta(minutes=31) + timedelta(seconds=S.STUCK_S + 60))
    row = w.db.one("SELECT * FROM signal WHERE category='summary:today'")
    assert row["state"] == "sent" and "Pay school" in w.outbound(f"{A.OUT_KIND}{row['signal_id']}")[0]["text"]


def test_today_and_week_preview_kinds_are_filled():
    assert PV.filled("today") and PV.filled("week")


# ---- producers: attention on vs off -----------------------------------------------------------------


async def test_matter_wake_is_a_signal_with_attention_on_and_direct_with_it_off(w):
    m = M.Matters(w.db)
    mid = m.open(
        M.PERSONAL,
        title="Call the bank",
        actor="shelly",
        origin="x",
        next_action_at=NOON + timedelta(minutes=5),
        next_action="ask about the fee",
    ).matter_id
    await w.h.gw.matters.deliver()  # the card
    w.h.clock.advance(6 * 60)
    await w.h.gw.matters.deliver()
    assert not [s for s in w.h.bot.sent() if "is due now" in s["text"]]
    sig = w.db.one("SELECT * FROM signal WHERE category='matter:wake'")
    assert sig is not None and sig["ref"] == str(mid)
    w.co._attention_started = True
    w.tick()
    await w.h.gw.flush_outbox()
    push = [s for s in w.h.bot.sent() if "is due now" in s["text"]]
    assert len(push) == 1 and labels(push[0]["reply_markup"]) == ["Done", "Snooze", "Useful", "Not for me"]
    # attention_delivery off: the producer sends directly again (the old wake line)
    w.switch(attention_delivery=False)
    mid2 = m.open(
        M.PERSONAL,
        title="Second",
        actor="shelly",
        origin="x",
        next_action_at=w.h.clock.t + timedelta(minutes=1),
    ).matter_id
    await w.h.gw.matters.deliver()
    w.h.clock.advance(120)
    await w.h.gw.matters.deliver()
    assert [s for s in w.h.bot.sent() if f"Matter {mid2} Second is due now" in s["text"]]
    assert not w.db.query("SELECT * FROM signal WHERE ref=?", (str(mid2),))


def test_attention_modules_run_no_model_and_no_process():
    """Rule 1: the coordinator side (attention, summaries' tick) imports no subprocess; the only
    model run is the worker step (run_model via the engine's restricted triage command)."""
    import ast
    from pathlib import Path

    for f in (Path(A.__file__), Path(S.__file__).parent.parent / "gateway" / "attention_buttons.py"):
        tree = ast.parse(f.read_text())
        names = {
            a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names
        }
        assert not names & {"subprocess", "Popen", "os.system"}, f
