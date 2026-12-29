"""Task 0088 (A9): trackers and the vacation tracker end to end (the design notes-5.4
and the A9 acceptance tests of section 10).

Over the real paths: the engine desk creates the tracker (his words), the awareness hook enqueues
the refresh, the mini worker leases it (email_path lease dispatch), the worker step reads the fake
harbor-mac (a ~200-event vacation fixture calendar), the model sessions are a fake runner, and the
completion is recorded (email_path on_complete dispatch) into entries, the note, ONE Ask card,
hints and signals.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from awareness_helpers import calls, fake_harbor_mac
from phase1_helpers import AUTH, MINI_TOKEN, STRANGER, Harness
from test_ask_tool import btn, callback

from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor.awareness import hooks as HK
from agent_harbor.awareness import memory as MEM
from agent_harbor.awareness import preview as PV
from agent_harbor.awareness import switches as SW
from agent_harbor.awareness import trackers as TR
from agent_harbor.engine import act
from agent_harbor.incidents import FENCE_BEGIN, FENCE_END
from agent_harbor.worker import engine_email as W
from agent_harbor.worker import engine_tracker as ET

NOW = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)  # Wednesday; the tracker runs in UTC here
SCOPE = "personal:owner"
CANCUN = date(2026, 12, 25)  # 30 days after NOW: the next trip, no flight or hotel booked


def ev(i, title, start, end, cal="Home", all_day=False, attendees=False):
    return {
        "id": f"E{i}",
        "calendar": cal,
        "calendar_id": f"C-{cal}",
        "title": title,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "all_day": all_day,
        "location": "",
        "notes": "secret note never leaves the worker",
        "url": "",
        "has_attendees": attendees,
    }


def day(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def allday(i, title, a: date, b: date, cal="Home"):
    """All-day from a to b inclusive (EventKit ends it at the next midnight)."""
    return ev(i, title, day(a), day(b + timedelta(days=1)), cal=cal, all_day=True)


def timed(i, title, d: date, h: int, hours: float = 1.0, cal="Home", attendees=False):
    s = day(d) + timedelta(hours=h)
    return ev(i, title, s, s + timedelta(hours=hours), cal=cal, attendees=attendees)


def fixture_calendar() -> list[dict]:
    evs = [
        # trips (in)
        timed("t1a", "Flight MEX-CUN AM 123", date(2025, 12, 20), 8, 2.5),
        allday("t1b", "Hotel Merida", date(2025, 12, 20), date(2025, 12, 28)),
        allday("t1c", "OOO", date(2025, 12, 22), date(2025, 12, 27), cal="Work"),
        allday("t2a", "Vacaciones Madrid", date(2025, 7, 3), date(2025, 7, 13)),
        timed("t2b", "Vuelo a Madrid IB 6402", date(2025, 7, 3), 18, 10),
        allday("t3", "Trip to Oaxaca", date(2025, 3, 7), date(2025, 3, 10)),
        allday("t4", "Vacaciones Vancouver", date(2026, 8, 1), date(2026, 8, 9)),
        allday("t5", "Cancún", CANCUN, CANCUN + timedelta(days=5)),
        # work (out) and the unclear ones
        allday("w1", "Out of office: offsite", date(2026, 5, 11), date(2026, 5, 13), cal="Work"),
        allday("w2", "Conference Guadalajara", date(2026, 9, 15), date(2026, 9, 17), cal="Work"),
        allday("s1", "Spring break", date(2025, 3, 17), date(2025, 3, 22), cal="Family"),
        allday("s2", "Spring break 2026", date(2026, 3, 16), date(2026, 3, 21), cal="Family"),
    ]
    # noise the code prefilter drops: a weekly meeting (one id), birthdays, a holiday feed,
    # ordinary timed events
    monday = date(2025, 11, 3)
    for k in range(60):
        e = timed("sync", "Weekly sync", monday + timedelta(weeks=k), 10, cal="Work", attendees=True)
        evs.append(e)
    for k in range(24):
        evs.append(
            allday(
                f"b{k}",
                f"Cumpleaños de Persona {k}",
                date(2025, 1, 5) + timedelta(days=30 * k),
                date(2025, 1, 5) + timedelta(days=30 * k),
                cal="Birthdays",
            )
        )
    for k in range(10):
        d = date(2025, 1, 1) + timedelta(days=60 * k)
        evs.append(allday(f"h{k}", f"Holiday {k}", d, d, cal="Holidays in Mexico"))
    titles = ["Dentista", "Lunch with Ana", "Budget review", "Call with bank", "Pediatra", "Cena"]
    for k in range(80):
        d = date(2025, 1, 2) + timedelta(days=9 * k)
        evs.append(timed(f"x{k}", titles[k % len(titles)], d, 13))
    # all-day single days (kept by the prefilter, out by the model)
    for k in range(12):
        d = date(2026, 1, 1) + timedelta(days=30 * k)
        evs.append(allday(f"r{k}", "Pay rent", d, d))
    return evs


def fenced(prompt: str) -> list[dict]:
    body = prompt.rsplit(FENCE_BEGIN, 1)[1].split(FENCE_END, 1)[0]
    return [json.loads(x) for x in body.splitlines() if x.strip()]


class FakeModel:
    """The three restricted sessions, by system prompt. Records every call."""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, prompt, *, system, schema, model, **kw):
        step = {TR.CLASSIFY_SYSTEM: "classify", TR.RESOLVE_SYSTEM: "resolve", TR.NOTE_SYSTEM: "note"}[system]
        self.calls.append({"step": step, "model": model, "prompt": prompt, "schema": schema, **kw})
        cost = {"total_cost_usd": 0.02}
        if step == "note":
            return {"note": "Vacations. 2025: 3 trips, 22 days off. Next: Cancún Dec 25-30."}, cost
        items = []
        for e in fenced(prompt):
            t = e["title"].lower()
            if "spring break" in t:
                v, c = "unsure", 0.4
            elif "conference" in t:
                v, c = ("out", 0.85) if step == "resolve" else ("unsure", 0.5)
            elif "offsite" in t:
                v, c = "out", 0.9
            elif any(w in t for w in ("flight", "vuelo", "hotel", "ooo", "vacaciones", "trip", "cancún")):
                v, c = "in", 0.95
            else:
                v, c = "out", 0.9
            items.append({"i": e["i"], "verdict": v, "confidence": c, "group": "", "reason": "fixture"})
        return {"items": items}, cost

    def steps(self) -> list[str]:
        return [c["step"] for c in self.calls]


@pytest.fixture(autouse=True)
def switches_file(tmp_path):
    p = tmp_path / "awareness.json"
    p.write_text("{}")  # an empty file = all on (a missing one keeps trackers off: finding 3)
    SW.set_path(p)
    yield p
    SW._DEFAULT = None


class Rig:
    def __init__(self, tmp: Path, monkeypatch, events=None):
        self.h = Harness(tmp)
        self.h.clock.t = NOW
        object.__setattr__(self.h.cfg, "matters_tz", "UTC")
        monkeypatch.setattr(ET, "_now", lambda: self.h.clock.t)
        assert (
            PF.ProfileStore(self.h.db).ensure_seed("owner", AUTH, profile_seed.SEED, profile_seed.SOURCES)
            == 1
        )
        self.dir = tmp / "libexec"
        self.helper = fake_harbor_mac(self.dir, events=fixture_calendar() if events is None else events)
        self.s = W.EngineSettings(helper=self.helper, state_dir=tmp / "engine", memory_gate=False)
        self.model = FakeModel()
        self.c = self.h.client(MINI_TOKEN)
        r = self.c.post(
            "/v1/register",
            json={
                "protocol_version": 1,
                "hostname": "h",
                "claude_version": "2.1.311",
                "capabilities": {W.ENGINE_CAPABILITY: True},
            },
        )
        assert r.status_code == 200, r.text
        self.desk = self.h.service.engine_desk
        conv = self.h.db.conversation_for(AUTH, None, None, "General", "mini-worker")
        # an act session: his words (origin words, actor = the owner)
        self.words = act.CallContext(
            "shelly", SCOPE, "owner", "owner", "words", None, conv["conversation_id"]
        )

    def create(self, **kw) -> int:
        args = {
            "title": "Vacations",
            "kind": "vacation",
            "brief": "Find all my vacations in my calendar, learn what is and isn't vacation,"
            " and help me plan.",
            **kw,
        }
        res = self.desk.call(self.words, "tracker_create", args)
        assert res.status == "ok", res.text
        return int(res.data["tracker_id"])

    def run(self, now=None) -> list:
        """The hook at the clock's time; lease, run and complete every queued step."""
        tids = TR.trackers_tick(self.h.service, now or self.h.clock.t)
        out = []
        for _ in tids:
            lease = self.c.post("/v1/lease/next").json()["task"]
            eng = lease["engine"]
            if eng.get("mode") == "tracker":
                res = ET.run_tracker(None, eng, self.s, runner=self.model)
            else:
                res = W.run_engine_task(None, lease, "mini", settings=self.s)
            eid, fence = lease["execution_id"], lease["fencing_token"]
            self.c.post(f"/v1/executions/{eid}/progress", json={"fencing_token": fence, "note": "running"})
            r = self.c.post(
                f"/v1/executions/{eid}/complete",
                json={
                    "fencing_token": fence,
                    "status": "completed" if res.ok else "failed",
                    "result": res.result,
                    "error": res.error,
                },
            )
            assert r.status_code == 200, r.text
            out.append((eng, res))
        return out

    def entries(self) -> dict[str, dict]:
        return {r["title"]: dict(r) for r in self.h.db.query("SELECT * FROM tracker_entry ORDER BY start")}

    def tracker(self, tid=1):
        return self.h.db.one("SELECT * FROM tracker WHERE tracker_id=?", (tid,))

    def signals(self, cat=None) -> list:
        rows = self.h.db.query("SELECT * FROM signal ORDER BY signal_id")
        return [r for r in rows if cat is None or r["category"] == cat]

    def usage(self) -> list:
        return self.h.db.query("SELECT kind, model, cost_usd FROM engine_usage ORDER BY usage_id")

    def cards(self) -> list:
        return self.h.db.query("SELECT * FROM outbound_message WHERE kind='tracker:card' ORDER BY id")


# ---- 1. code pieces (pure) ---------------------------------------------------------------------------


def test_prefilter_hints_and_groups():
    t = {"kind": "vacation", "title": "Vacations", "brief": "my vacations"}
    weekly = ET._weekly_ids(fixture_calendar())
    evs = {e["id"]: e for e in fixture_calendar()}
    assert weekly == {"Esync"}
    cand = {k: ET.candidate(e, e["id"] in weekly) for k, e in evs.items()}
    why = {k: TR.prefilter(c, t, "UTC") for k, c in cand.items()}
    assert why["Esync"] == "weekly" and why["Eb0"] == "birthday" and why["Eh0"] == "holiday feed"
    assert why["Ex0"] == "not travel-like" and why["Et1a"] is None and why["Er0"] is None
    assert why["Es1"] is None and why["Ew2"] is None
    # hints: newest wins, calendar and title words, accents ignored
    hints = [{"if": {"title_has": "spring break", "calendar": "family"}, "then": "out"}]
    assert TR.apply_hints(hints, "Spring Break 2027", "Family") == "out"
    assert TR.apply_hints(hints, "Spring break", "Home") is None
    assert TR.apply_hints([{"if": {"title_has": "cancun"}, "then": "in"}], "Cancún", None) == "in"
    # proposed hints from his answers: one per answer, plus a shared word of the same calendar
    a = {"title": "Spring break 2026", "calendar": "Family", "verdict": "out"}
    b = {"title": "Easter break", "calendar": "Family", "verdict": "out"}
    got = TR.propose_hints([a], [a, b])
    assert {"if": {"title_has": "spring break", "calendar": "family"}, "then": "out"} in got
    assert {"if": {"title_has": "break", "calendar": "family"}, "then": "out"} in got
    # groups: the Merida flight, hotel and OOO are one trip; a "part" entry joins the nearest trip
    items = [
        {**cand["Et1a"], "key": "a"},
        {**cand["Et1b"], "key": "b"},
        {**cand["Et1c"], "key": "c"},
        {**cand["Et3"], "key": "d"},
        {**cand["Es1"], "key": "e", "part": True},
    ]
    g = TR.group_entries(items, "UTC")
    assert g["a"] == g["b"] == g["c"] == "g2025-12-20" and g["d"] == "g2025-03-07"
    assert g["e"] == "g2025-03-07"  # Mar 17 is within 14 days of the Oaxaca trip
    grps = TR.groups([{**i, "verdict": "in", "group_key": g[i["key"]]} for i in items], "UTC")
    note = TR.code_note("Vacations", "vacation", grps, date(2026, 1, 10))
    assert (
        note.startswith("Vacations. 2025: 2 trips,") and "Merida Dec 20-28" in note and "none planned" in note
    )


# ---- 2. the vacation tracker end to end ----------------------------------------------------------------


async def test_vacation_tracker_end_to_end(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    h = rig.h
    tid = rig.create()
    # his words in an act session: one Pilot line with [Undo]
    confirm = h.db.one("SELECT * FROM outbound_message ORDER BY id DESC LIMIT 1")
    assert (
        "Tracking Vacations (tracker 1). First pass now; I'll ask about the unclear ones once."
        in confirm["text"]
    )
    assert "Undo" in confirm["reply_markup"]
    t = rig.tracker(tid)
    assert (t["person"], t["scope"], t["caller"], t["owner"], t["kind"]) == (
        "owner",
        SCOPE,
        "shelly",
        "owner",
        "vacation",
    )
    assert json.loads(t["sources"]) == {"calendar": {"calendars": "all", "window_days": [-730, 365]}}
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (t["job_id"],))
    assert TR.is_tracker_job(job) and job["next_run_at"] is None  # the hook fires it, never the scheduler

    # first pass at once: three years of calendar in 31-day chunks, three model sessions
    [(eng, res)] = rig.run()
    assert res.ok and eng["mode"] == "tracker" and eng["person"] == "owner" and eng["scope"] == SCOPE
    assert eng["models"] == {"classify": "sonnet", "resolve": "opus", "note": "sonnet"}
    reads = [c for c in calls(rig.dir) if c["argv"][:2] == ["cal", "events"]]
    assert len(reads) == 36
    assert rig.model.steps() == ["classify", "resolve", "note"]
    assert [c["model"] for c in rig.model.calls] == ["sonnet", "opus", "sonnet"]
    # prefilter: ~200 events -> 25 candidates; the noise never reaches the model
    sent = fenced(rig.model.calls[0]["prompt"])
    titles = {e["title"] for e in sent}
    assert len(sent) == 24 and len(fixture_calendar()) == 198
    assert not titles & {"Weekly sync", "Dentista", "Holiday 0"} and not any("Cumple" in x for x in titles)
    assert all("secret note" not in c["prompt"] for c in rig.model.calls)  # notes never leave the worker
    assert "secret note" not in res.result
    # the second pass got only the unclear ones (plus his rules and past answers)
    assert {e["title"] for e in fenced(rig.model.calls[1]["prompt"])} == {
        "Conference Guadalajara",
        "Spring break",
        "Spring break 2026",
    }
    # restricted sessions with a schema; the brief is outside the fence, entry text inside
    assert (
        rig.model.calls[0]["schema"] == TR.CLASSIFY_SCHEMA and rig.model.calls[2]["schema"] == TR.NOTE_SCHEMA
    )
    head = rig.model.calls[0]["prompt"].split(FENCE_BEGIN, 1)[0]
    assert "Find all my vacations" in head and "Hotel Merida" not in head

    es = rig.entries()
    rows = h.db.query("SELECT person, scope FROM tracker_entry")
    assert len(rows) == 24 and all(tuple(r) == ("owner", SCOPE) for r in rows)
    assert es["Hotel Merida"]["verdict"] == "in" and es["Conference Guadalajara"]["verdict"] == "out"
    assert es["Spring break"]["verdict"] == es["Spring break 2026"]["verdict"] == "unsure"
    assert es["Pay rent"]["verdict"] == "out"
    merida = {es[x]["group_key"] for x in ("Flight MEX-CUN AM 123", "Hotel Merida", "OOO")}
    assert merida == {"g2025-12-20"}
    assert es["Vacaciones Madrid"]["group_key"] == es["Vuelo a Madrid IB 6402"]["group_key"] == "g2025-07-03"
    t = rig.tracker(tid)
    assert t["note"].startswith("Vacations. 2025: 3 trips") and t["note_trust"] == "T3"
    assert t["last_refreshed_at"] is not None
    # every model run in engine_usage, kind tracker, with its model
    assert [tuple(u) for u in rig.usage()] == [
        ("tracker", "sonnet", 0.02),
        ("tracker", "opus", 0.02),
        ("tracker", "sonnet", 0.02),
    ]

    # ONE Ask card for the unsure entries (not in quiet hours: 09:00)
    [card] = rig.cards()
    assert "Vacations: I found 5 trips. Not sure about 2:" in card["text"]
    assert "1. Spring break (Family, Mar 17-22)" in card["text"]
    labels = [b["text"] for r in json.loads(card["reply_markup"])["inline_keyboard"] for b in r]
    assert labels[:3] == ["1: Vacation", "1: Not vacation", "1: Part"] and labels[-1] == "Skip the rest"
    assert {e["ask_id"] for e in es.values() if e["verdict"] == "unsure"} == {
        h.db.one("SELECT event_id FROM tracker_event WHERE kind='asked'")[0]
    }

    # nudge: Cancún in 30 days, no flight or hotel -> a `today` signal (A7 decides delivery)
    [nudge] = rig.signals("tracker:nudge")
    assert nudge["urgency"] == "today" and nudge["source"] == "tracker" and nudge["person"] == "owner"
    assert nudge["title"] == "Cancún trip in 30 days: I see no flight or hotel. Want me to look?"
    assert nudge["due_at"] == "2026-12-25T00:00:00Z"

    # a second refresh with no changes: zero model runs, no new card
    res = rig.desk.call(rig.words, "tracker_refresh", {"id": tid})
    assert res.status == "ok"
    [(eng, res)] = rig.run()
    assert res.ok and len(rig.model.calls) == 3 and len(rig.usage()) == 3 and len(rig.cards()) == 1
    rep = json.loads(res.result)["engine"]
    assert rep["entries"] == [] and rep["runs"] == [] and rep["note"] is None

    # someone else's tap: refused; his tap through the gateway: verdict, hint, the other settled
    data = btn(card["reply_markup"], "1: Not vacation")
    await h.gw.handle_update(callback(h, data, user=STRANGER))
    assert rig.entries()["Spring break"]["verdict_by"] == "model"
    await h.gw.handle_update(callback(h, data))
    es = rig.entries()
    assert (es["Spring break"]["verdict"], es["Spring break"]["verdict_by"]) == ("out", "owner")
    assert (es["Spring break 2026"]["verdict"], es["Spring break 2026"]["verdict_by"]) == ("out", "hint")
    hints = json.loads(rig.tracker(tid)["hints"])
    assert {
        "if": {"title_has": "spring break", "calendar": "family"},
        "then": "out",
        "from": "answers",
        "at": "2026-11-25",
    } in hints
    ev_hint = h.db.one("SELECT * FROM tracker_event WHERE kind='hint_added'")
    assert json.loads(ev_hint["detail"])["settled"] == 1  # shown in the tracker's history
    assert TR.on_tap(h.service, AUTH, AUTH, "private", data) == ("Already answered.", False)

    # nothing left on the card: the note is rewritten at once, one note run only
    [(eng, res)] = rig.run()
    assert eng["note_stale"] is True and rig.model.steps()[3:] == ["note"]
    # and the next morning's refresh (06:00) costs nothing
    h.clock.t = datetime(2026, 11, 26, 6, 5, tzinfo=UTC)
    assert len(rig.run()) == 1 and len(rig.model.calls) == 4

    # /tracker shows the note and the entries, with [Wrong n] and the tracker row
    await h.send("/tracker 1")
    sent = h.bot.sent()[-1]
    assert "Note: Vacations. 2025: 3 trips" in sent["text"] and "Trips (5):" in sent["text"]
    assert "Hotel Merida" in sent["text"] and "Cancún" in sent["text"]
    kb = json.dumps(sent["reply_markup"].to_dict())
    assert "Wrong" in kb and "Refresh" in kb and "Archive" in kb
    await h.send("/trackers")
    assert "1. Vacations (vacation, active, 8 in" in h.bot.sent()[-1]["text"]
    # [Wrong] on an entry flips it (his answer)
    wrong = TR.callback(
        "w",
        es["Pay rent"]["entry_id"],
        TR.entry_hash(
            rig.tracker(tid),
            h.db.one("SELECT * FROM tracker_entry WHERE entry_id=?", (es["Pay rent"]["entry_id"],)),
        ),
    )
    assert TR.on_tap(h.service, AUTH, AUTH, "private", wrong)[1] is True
    assert tuple(
        h.db.one(
            "SELECT verdict, verdict_by FROM tracker_entry WHERE entry_id=?", (es["Pay rent"]["entry_id"],)
        )
    ) == ("in", "owner")


async def test_nudges_at_30_7_and_1_days_are_signals(tmp_path, monkeypatch):
    rig = Rig(
        tmp_path,
        monkeypatch,
        events=[
            allday("c", "Vacaciones Cancún", CANCUN, CANCUN + timedelta(days=4)),
            timed("f", "Flight to Cancun AM 500", CANCUN, 8),
        ],
    )
    rig.create(sources={"calendar": {"window_days": [-30, 60]}})
    rig.run()
    assert [s["title"] for s in rig.signals("tracker:nudge")] == [
        "Cancún trip in 30 days: I see no hotel. Want me to look?"
    ]
    rig.run()  # the same day again: deduped, nothing new
    assert len(rig.signals("tracker:nudge")) == 1
    rig.h.clock.t = day(CANCUN - timedelta(days=7)) + timedelta(hours=9)
    rig.run()
    rig.h.clock.t = day(CANCUN - timedelta(days=1)) + timedelta(hours=9)
    rig.run()
    got = [(s["urgency"], s["title"]) for s in rig.signals("tracker:nudge")]
    assert got[1:] == [("today", "Cancún in a week. Set an out-of-office?"), ("today", "Cancún tomorrow.")]
    assert len({s["dedupe_key"] for s in rig.signals("tracker:nudge")}) == 3
    assert rig.h.db.one("SELECT COUNT(*) FROM outbound_message WHERE kind='alert'")[0] == 0


async def test_card_waits_for_quiet_hours_to_end(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    rig.h.clock.t = datetime(2026, 11, 25, 23, 0, tzinfo=UTC)  # quiet hours (22:00-07:00)
    rig.create()
    rig.run()
    assert (
        rig.cards() == []
        and rig.h.db.one("SELECT COUNT(*) FROM tracker_entry WHERE verdict='unsure'")[0] == 2
    )
    rig.h.clock.t = datetime(2026, 11, 26, 7, 1, tzinfo=UTC)
    TR.post_card_if_due(rig.h.service)
    assert len(rig.cards()) == 1


# ---- 3. ships dark, switch, words -----------------------------------------------------------------------


def test_nothing_is_created_by_deploy_or_maintenance(tmp_path):
    h = Harness(tmp_path)
    for k in range(4):  # migrations ran; maintenance ticks across the 06:00 slot
        h.clock.t = datetime(2026, 11, 25, 5, 0, tzinfo=UTC) + timedelta(hours=k)
        h.service.maintenance()
        assert TR.trackers_tick(h.service, h.clock.t) == []
    assert h.db.one("SELECT COUNT(*) FROM tracker")[0] == 0
    assert h.db.one("SELECT COUNT(*) FROM tracker_entry")[0] == 0
    assert not [j for j in h.db.query("SELECT * FROM job") if TR.is_tracker_job(j)]
    assert any(x.name == "trackers" and x.switch == "trackers" for x in HK.HOOKS)


def test_switch_off_nothing_runs(tmp_path, monkeypatch, switches_file):
    rig = Rig(tmp_path, monkeypatch)
    tid = rig.create()
    queued = TR.trackers_tick(rig.h.service, rig.h.clock.t)  # queued, then switched off
    assert len(queued) == 1
    switches_file.write_text(json.dumps({"trackers": False}))
    runner = HK.HookRunner(tmp_path / "hooks.json", "UTC", hooks=HK.HOOKS)
    assert "trackers" not in runner.run(rig.h.service, rig.h.clock.t)
    lease = rig.c.post("/v1/lease/next").json()["task"]
    assert lease["engine"]["mode"] == "closed" and "trackers off" in lease["engine"]["decision"]
    res = W.run_engine_task(None, lease, "mini", settings=rig.s)
    rig.c.post(
        f"/v1/executions/{lease['execution_id']}/complete",
        json={"fencing_token": lease["fencing_token"], "status": "completed", "result": res.result},
    )
    assert calls(rig.dir) == [] and rig.model.calls == [] and rig.usage() == []
    assert rig.h.db.one("SELECT state FROM job_run")[0] == "ok"
    for op, args in (
        ("tracker_create", {"title": "Running", "brief": "my runs"}),
        ("tracker_refresh", {"id": tid}),
    ):
        r = rig.desk.call(rig.words, op, args)
        assert r.status == "refused" and "switched off" in r.text
    assert rig.desk.call(rig.words, "tracker_list", {}).status == "ok"  # reading still works


def test_ops_undo_scope_and_only_his_answers(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    # reminders: a design source no package reads yet (A10 reads mail, drive, web)
    tid = rig.create(sources={"calendar": {"calendars": "all"}, "reminders": {}})
    assert json.loads(rig.tracker(tid)["sources"]) == {
        "calendar": {"calendars": "all", "window_days": [-730, 365]}
    }
    last = rig.h.db.one("SELECT text FROM outbound_message ORDER BY id DESC LIMIT 1")[0]
    assert "reminders not read yet" in last
    assert (
        rig.desk.call(rig.words, "tracker_create", {"title": "vacations", "brief": "x"}).status == "refused"
    )
    # [Undo] of the create archives it (and cancels its job)
    row = rig.h.db.one("SELECT * FROM engine_action WHERE type='tracker_create'")
    msg, ok = rig.desk.undo(AUTH, AUTH, "private", act.undo_callback(row["action_id"], row["payload_hash"]))
    assert ok and rig.tracker(tid)["status"] == "archived"
    assert (
        rig.h.db.one("SELECT status FROM job WHERE job_id=?", (rig.tracker(tid)["job_id"],))[0] == "cancelled"
    )
    assert rig.desk.call(rig.words, "tracker_resume", {"id": tid}).status == "ok"
    # a chat session (the agent acting) cannot answer for him
    chat = act.CallContext("shelly", SCOPE, "owner", "shelly", "chat", None, None)
    r = rig.desk.call(chat, "tracker_answer", {"id": tid, "rule_text": "conferences are work"})
    assert r.status == "refused" and "own answer" in r.text
    # another scope sees nothing
    other = act.CallContext("shelly", "personal:andy", "andy", "andy", "command", None, None)
    assert rig.desk.call(other, "tracker_show", {"id": tid}).status == "refused"
    # a rule he states in words: a hint and a `stated` memory preference
    facts = []
    monkeypatch.setattr(MEM, "add_fact", lambda c, *a, **k: facts.append(a) or 1)
    r = rig.desk.call(
        rig.words,
        "tracker_answer",
        {
            "id": tid,
            "rule_text": "Conferences are work, not vacation",
            "rule": {"title_has": "conference", "then": "out"},
        },
    )
    assert r.status == "ok" and "Learned: 'conference' = not vacation" in r.text
    assert facts == [
        (
            "owner",
            SCOPE,
            "preference",
            "Vacations",
            "Conferences are work, not vacation",
            "stated",
            "tracker",
            f"tracker:{tid}",
        )
    ]
    assert json.loads(rig.tracker(tid)["hints"])[-1]["from"] == "stated"


def test_preview_kind_tracker_refresh(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    tid = rig.create()
    assert PV.filled("tracker_refresh")
    task = PV.enqueue(
        rig.h.db,
        rig.h.cfg,
        "tracker_refresh",
        {"id": str(tid)},
        person="owner",
        scope=SCOPE,
        caller="shelly",
    )
    assert task
    lease = rig.c.post("/v1/lease/next").json()["task"]
    eng = lease["engine"]
    assert eng["mode"] == "preview" and eng["data"]["tracker_id"] == tid and eng["model"] == "sonnet"
    out = ET.preview_run(None, eng, settings=rig.s, runner=rig.model)
    assert out["model_run"] is True and rig.model.steps() == ["classify"]  # one classifier run only
    assert "Groups (5):" in out["text"] and "Would ask about (3):" in out["text"]
    assert rig.h.db.one("SELECT COUNT(*) FROM tracker_entry")[0] == 0  # writes nothing
