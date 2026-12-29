"""Integration 0117 I2 (wave 2 of the 2026-10-29 night): the cross points between S1-S4, L2, F3,
B1 and W1 that no single package suite can see. One section per I2 fix."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from phase1_helpers import AUTH, Harness

from agent_harbor import job_repair as JR
from agent_harbor import profile as PF
from agent_harbor import profile_seed
from agent_harbor import school as S
from agent_harbor.engine import jobs as J
from agent_harbor.engine.store import EngineStore, JobSpec

P, SC = "owner", "personal:owner"
TZ = "America/Denver"


@pytest.fixture
def h(tmp_path, monkeypatch, _awareness_switches_legacy) -> Harness:
    from agent_harbor.awareness import switches as SW

    monkeypatch.setenv("TZ", "UTC")
    JR._SWEPT.clear()
    sw = tmp_path / "awareness-i2.json"
    data = json.loads(_awareness_switches_legacy.read_text())
    sw.write_text(json.dumps({**data, "job_repair": True, "school": True}))
    SW.set_path(sw)
    h = Harness(tmp_path)
    h.clock.t = datetime(2026, 10, 29, 21, 30, tzinfo=UTC)
    assert PF.ProfileStore(h.db).ensure_seed(P, AUTH, profile_seed.SEED, profile_seed.SOURCES) == 1
    yield h
    SW.set_path(_awareness_switches_legacy)


def _school_jobs(h) -> list:
    S.seed(h.db, person=P, scope=SC, caller="shelly", owner=P, today=date(2026, 10, 29), tz=TZ)
    rows = h.db.query("SELECT * FROM job WHERE kind='watch' ORDER BY job_id")
    rows = [r for r in rows if json.loads(r["config"]).get("source") == S.JOB_SOURCE]
    assert len(rows) == 2 and all(r["next_run_at"] is None for r in rows)
    return rows


def _fail(h, job_id: int, error: str = "no school page could be read") -> None:
    """A failed school check through EngineStore.finish_run (school._finish_run's path)."""
    store = EngineStore(h.db)
    job = store.job(job_id)
    run_id = store.insert_run(job, h.db.clock() + timedelta(seconds=h.next_uid()), "dispatched", late=False)
    store.finish_run(run_id, False, error)


# ---- fix a: S1 school jobs have a registered (hook-fired) runner ---------------------------------------


def test_school_watch_is_a_registered_hook_fired_runner():
    import subprocess
    import sys

    cfg = {"source": S.JOB_SOURCE, "child": "maya"}
    assert J.has_runner("watch", cfg) and J.hook_fired("watch", cfg)
    assert "school" in J.runners()["watch"]
    assert not J.has_runner("run", {"source": "school"}) and not J.hook_fired("watch", {"source": "mail"})
    code = "from agent_harbor.engine import jobs as J; print(J.has_runner('watch', {'source': 'school'}))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "True", out.stderr


def test_job_repair_never_touches_a_healthy_school_job(h):
    jobs = _school_jobs(h)
    assert JR.sweep_candidates(h.db, h.db.clock()) == []
    JR.sweep(h.service, h.db.clock())
    assert h.db.one("SELECT COUNT(*) FROM job_repair")[0] == 0
    for j in jobs:
        # no proposal can drop it as "runner-less" or convert it away to something that runs
        with pytest.raises(JR.Refused, match="no runner"):
            JR.validate(h.db, j, {"action": "convert_kind", "kind": "run"})
        after, _ = JR.validate(h.db, j, {"action": "fix_config", "patch": {"title": "School (checked)"}})
        assert json.loads(after["config"])["source"] == "school"


def test_a_failing_school_job_is_diagnosed_with_the_school_runner_present(h, monkeypatch):
    from test_job_repair_f3 import register, run_step

    jid = int(_school_jobs(h)[0]["job_id"])
    _fail(h, jid)
    _fail(h, jid)  # a watch waits for two failures in a row
    (row,) = h.db.query("SELECT * FROM job_repair WHERE job_id=?", (jid,))
    assert row["status"] == "proposed"
    with h.db.tx() as c:
        data = JR.gather(c, SC, jid)
    assert "school" in data["runners"]["watch"]
    c = register(h)
    _, seen = run_step(
        h, c, monkeypatch, {"action": "fix_config", "patch": {"title": "School brief: Maya"}, "reason": "x"}
    )
    assert "watch: " in seen["prompt"] and "school" in seen["prompt"].split("have a runner:")[1].split(".")[0]
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    (row,) = h.db.query("SELECT * FROM job_repair WHERE job_id=?", (jid,))
    assert row["status"] == "applied", row["diagnosis"]
    # still fired only by the 15:30 school hook: the repair gave it no scheduler slot
    assert job["next_run_at"] is None and job["next_slot"] is None
    assert json.loads(job["config"]) == {"source": "school", "child": json.loads(job["config"])["child"]}


def test_no_repair_turns_another_job_into_a_school_job(h):
    store = EngineStore(h.db)
    jid = store.create_job(
        JobSpec(
            caller="shelly",
            scope=SC,
            owner=P,
            creator="owner",
            kind="watch",
            title="EXA page",
            schedule="every 6h",
            tz="UTC",
            brief="",
            config={"source": "web", "url": "https://www.school.example/page/2nd-grade"},
        )
    )
    job = h.db.one("SELECT * FROM job WHERE job_id=?", (jid,))
    with pytest.raises(JR.Refused, match="created only by its package"):
        JR.validate(h.db, job, {"action": "fix_config", "patch": {"config": {"source": "school"}}})


# ---- fix c: S2 flight status and fare lookups go through B1's browser contract, read-only ------------


class _FakeBrowser:
    """B1's backend interface (running / ensure / call) recording what S2 asks for."""

    def __init__(self, busy: bool = False):
        self.busy, self.ensured, self.ops, self.urls = busy, [], [], []
        self.open = False

    def running(self):
        return {"pid": 1, "task_id": None} if self.open or self.busy else None

    def ensure(self, person, scope, task_id, *, throwaway, caller, owner):
        if self.busy:
            return False, "busy: the browser is in use by another task", {"busy": True}
        self.ensured.append({"person": person, "scope": scope, "task_id": task_id, "throwaway": throwaway})
        self.open = True
        return True, "started", {}

    def call(self, req, timeout_s=None):
        self.ops.append(req["op"])
        if req["op"] == "open":
            self.urls.append(req["url"])
            return {"ok": True, "text": "opened", "data": {"session_id": "s", "url": req["url"]}}
        if req["op"] == "read":
            return {"ok": True, "text": "page read", "data": {"text": "UA1234 On time Gate B12 USD 312"}}
        if req["op"] == "close":
            self.open = False
            return {"ok": True, "text": "closed", "data": {"closed": True}}
        raise AssertionError(f"S2 must never {req['op']}")


@pytest.fixture
def browser_on(tmp_path, monkeypatch, _awareness_switches_legacy):
    from agent_harbor.awareness import switches as SW
    from agent_harbor.browser import api, guard

    sw = tmp_path / "awareness-browser.json"
    data = json.loads(_awareness_switches_legacy.read_text())
    sw.write_text(json.dumps({**data, "browser": True, "travel": True}))
    SW.set_path(sw)
    monkeypatch.setenv("HARBOR_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(guard, "_resolve", lambda host, timeout, resolver: ["93.184.216.34"])  # public
    yield api
    api.set_backend(None)
    SW.set_path(_awareness_switches_legacy)


def test_status_and_fare_lookups_use_a_throwaway_profile_and_only_read(browser_on):
    from agent_harbor import travel_monitor as TM
    from agent_harbor import travel_worker as TW
    from agent_harbor.browser import guard

    status_url = TM.status_url("UA", "1234")
    watch = {"origin": "DEN", "destination": "MEX", "depart_from": "2027-02-12", "currency": "USD"}
    fare_url = TM.fare_url(watch)
    # B1's only site policy is the URL guard: both public read-only lookups pass it
    assert guard.check_url(status_url) is None and guard.check_url(fare_url) is None
    assert "flightaware.com" in status_url and "google.com/travel/flights" in fare_url
    fake = _FakeBrowser()
    browser_on.set_backend(fake)
    text, state = TW.read_page(browser_on, P, SC, status_url)
    assert state == "ok" and "Gate B12" in text
    text, state = TW.read_page(browser_on, P, SC, fare_url)
    assert state == "ok"
    assert fake.urls == [status_url, fare_url]
    assert all(e["throwaway"] is True and e["person"] == P and e["scope"] == SC for e in fake.ensured)
    assert fake.ops == ["open", "read", "close", "open", "read", "close"]  # never act, type or click


def test_a_busy_or_switched_off_browser_is_a_quiet_stop_and_never_closes_another_task(
    browser_on, tmp_path, _awareness_switches_legacy
):
    from agent_harbor import travel_worker as TW
    from agent_harbor.awareness import switches as SW

    fake = _FakeBrowser(busy=True)
    browser_on.set_backend(fake)
    data = {"watches": [{"id": 1, "origin": "DEN", "destination": "MEX", "depart_from": "2027-02-12"}] * 3}
    out = TW._fare({"person": P, "scope": SC}, data, browser_on)
    assert out["browser"] == TW.BROWSER_BUSY and fake.ops == []  # one try, no close of the other task
    off = tmp_path / "awareness-off.json"
    off.write_text(json.dumps({**json.loads(_awareness_switches_legacy.read_text()), "browser": False}))
    SW.set_path(off)
    fake = _FakeBrowser()
    browser_on.set_backend(fake)
    _, state = TW.read_page(browser_on, P, SC, "https://www.flightaware.com/live/flight/UA1234")
    assert state == TW.BROWSER_OFF and fake.ensured == [] and fake.ops == []


# ---- fix d: destination weather once in the Travel section (S2 trip + W1 calendar travel) ------------


def test_travel_section_shows_destination_weather_once(tmp_path, monkeypatch, _awareness_switches_legacy):
    from test_weather_w1 import GEO, NOW, _coordinator_cache_place

    from agent_harbor import weather as WX
    from agent_harbor.awareness import summaries as SUM
    from agent_harbor.awareness import switches as SW

    monkeypatch.setattr(WX, "HTTP", lambda *a, **k: pytest.fail("network"))
    monkeypatch.setenv("HARBOR_WEATHER_DB", str(tmp_path / "local" / "weather.sqlite"))
    sw = tmp_path / "awareness-wx.json"
    base = json.loads(_awareness_switches_legacy.read_text())
    sw.write_text(json.dumps({**base, "weather": True, "travel": True}))
    SW.set_path(sw)
    try:
        h = Harness(tmp_path)
        _coordinator_cache_place(h.db)
        g = GEO["Mexico City"]  # the calendar names the same city another way
        alias = "Mexico City, Mexico"
        WX._put(
            h.db, P, SC, "geocode", "geocode", f"place:{alias.casefold()}", alias, None, None,
            WX._iso(NOW), WX._iso(NOW + timedelta(days=30)), 200, WX._shape_geocode({"results": [g]}),
        )  # fmt: skip
        dep = NOW + timedelta(days=2)
        h.db.conn.execute(
            "INSERT INTO trip (caller, scope, owner, person, title, destination, start_at, tz, status,"
            " created_at, updated_at) VALUES ('shelly', ?, ?, ?, 'Mexico City', 'Mexico City', ?, 'UTC',"
            " 'planned', ?, ?)",
            (SC, P, P, WX._iso(dep), h.db.now(), h.db.now()),
        )
        h.db.conn.execute(  # the same journey in the calendar (S2's approved [Add to calendar])
            "INSERT INTO calendar_period (person, scope, kind, title, start, end, place, created_by,"
            " created_at, updated_at) VALUES (?,?,'travel','Flight to Mexico City',?,?,?,'job:1',?,?)",
            (P, SC, WX._iso(dep), WX._iso(dep + timedelta(hours=4)), alias, h.db.now(), h.db.now()),
        )
        items = SUM.provider_items(h.db, P, SC, "today", NOW, "UTC")
        weather = [i for i in items if i["section"] == "travel" and i["text"].startswith("Weather in")]
        assert len(weather) == 1 and weather[0]["ref"].startswith("weather:trip:"), weather
        # another trip day from the calendar still gets its own line
        h.db.conn.execute(
            "INSERT INTO calendar_period (person, scope, kind, title, start, end, place, created_by,"
            " created_at, updated_at) VALUES (?,?,'travel','Side trip',?,?,?,'job:1',?,?)",
            (P, SC, WX._iso(dep + timedelta(days=1)), WX._iso(dep + timedelta(days=1)), alias, h.db.now(),
             h.db.now()),
        )  # fmt: skip
        items = SUM.provider_items(h.db, P, SC, "today", NOW, "UTC")
        assert len([i for i in items if i["text"].startswith("Weather in")]) == 2
    finally:
        SW.set_path(_awareness_switches_legacy)


# ---- fix h: Rule 1, worker-only halves of shared modules are refused in the coordinator ---------------


def test_worker_only_seams_refuse_in_the_coordinator_process(monkeypatch):
    from agent_harbor import job_repair, replan, role_seam, subscriptions
    from agent_harbor.browser import takeover_card

    assert role_seam.worker_attr("agent_harbor.worker.engine_learn", "run_session")  # worker / tests
    monkeypatch.setitem(role_seam._ROLE, "role", None)
    role_seam.mark_coordinator()
    try:
        with pytest.raises(role_seam.WorkerOnly):
            role_seam.worker_attr("agent_harbor.worker.engine_learn", "run_session")
        with pytest.raises(role_seam.WorkerOnly):
            job_repair._session(None, "s", "p", {}, "sonnet", 10, lambda: True)
        with pytest.raises(role_seam.WorkerOnly):
            replan._memory_gate()
        with pytest.raises(role_seam.WorkerOnly):
            subscriptions._real_search("owner", "personal:owner", [])
        # the coordinator's viewer lookup is plain reads (env, browser-ports.json), no process
        monkeypatch.setenv("HARBOR_BROWSER_VIEWER_HOST", "mini.tail0000.ts.net")
        assert takeover_card.viewer_base(home="/nonexistent") == "https://mini.tail0000.ts.net:8443"
    finally:
        role_seam._ROLE["role"] = None


def test_coordinator_main_marks_its_process():
    import inspect

    from agent_harbor.coordinator import main

    assert "role_seam.mark_coordinator()" in inspect.getsource(main.run)
